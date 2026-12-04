import uuid
import dataclasses
from collections.abc import Iterator

import pytest
from unittest.mock import MagicMock, patch

from asgiref.sync import async_to_sync

from posthog.models import OrganizationMembership, User

from products.tasks.backend.exceptions import ResumeSnapshotCredentialScrubError, TaskInvalidStateError
from products.tasks.backend.logic.services.agentsh import GITHUB_ENV_FILE, OAUTH_ENV_FILE
from products.tasks.backend.logic.services.connection_token import reset_sandbox_jwt_key_cache
from products.tasks.backend.logic.services.sandbox import ExecutionResult
from products.tasks.backend.models import SandboxEnvironment
from products.tasks.backend.state_accessors import TASK_OWNERSHIP_VERSION_STATE_KEY
from products.tasks.backend.temporal.process_task.activities.get_task_processing_context import TaskProcessingContext
from products.tasks.backend.temporal.process_task.activities.provision_sandbox import (
    InjectFreshTokensOnResumeInput,
    PrepareSandboxForRepositoryInput,
    _build_environment_variables,
    inject_fresh_tokens_on_resume,
    prepare_sandbox_for_repository,
)
from products.tasks.backend.tests.test_api import TEST_RSA_PRIVATE_KEY


@pytest.mark.django_db(transaction=True)
class TestInjectFreshTokensOnResumeActivity:
    @pytest.fixture
    def sandbox_jwt_key(self, settings) -> Iterator[None]:
        settings.SANDBOX_JWT_PRIVATE_KEY = TEST_RSA_PRIVATE_KEY
        reset_sandbox_jwt_key_cache()
        yield
        reset_sandbox_jwt_key_cache()

    @pytest.fixture
    def sandbox(self):
        fake = MagicMock()
        fake.execute.return_value = ExecutionResult(stdout="", stderr="", exit_code=0)
        fake.write_file.return_value = ExecutionResult(stdout="", stderr="", exit_code=0)
        return fake

    def test_refreshes_git_remote_url_and_credential_files(
        self, activity_environment, task_context, test_task, sandbox
    ):
        with (
            patch(
                "products.tasks.backend.temporal.process_task.activities.provision_sandbox.get_sandbox_class_for_sandbox_id",
                **{"return_value.get_by_id.return_value": sandbox},
            ),
            patch(
                "products.tasks.backend.temporal.process_task.activities.provision_sandbox.get_sandbox_github_token",
                return_value="ghs_new",
            ),
            patch(
                "products.tasks.backend.temporal.process_task.activities.provision_sandbox.create_oauth_access_token_for_run",
                return_value="oauth_new",
            ),
        ):
            async_to_sync(activity_environment.run)(
                inject_fresh_tokens_on_resume,
                InjectFreshTokensOnResumeInput(
                    context=task_context,
                    sandbox_id="sandbox-abc",
                    repository=task_context.repository,
                ),
            )

        assert sandbox.execute.call_count == 5
        remote_command = next(
            call.args[0] for call in sandbox.execute.call_args_list if "git remote set-url origin" in call.args[0]
        )
        assert "git remote set-url origin" in remote_command
        assert "x-access-token:ghs_new" in remote_command
        assert task_context.repository in remote_command

        assert [call.args for call in sandbox.write_file.call_args_list] == [
            (GITHUB_ENV_FILE, b""),
            (GITHUB_ENV_FILE, b"GITHUB_TOKEN=ghs_new\x00GH_TOKEN=ghs_new\x00"),
            (OAUTH_ENV_FILE, b"POSTHOG_PERSONAL_API_KEY=oauth_new\x00"),
        ]
        assert [call.args[0] for call in sandbox.execute.call_args_list if "chmod 600" in call.args[0]] == [
            f"chmod 600 {GITHUB_ENV_FILE}",
            f"chmod 600 {GITHUB_ENV_FILE}",
            f"chmod 600 {OAUTH_ENV_FILE}",
        ]

    @pytest.mark.parametrize(
        "task_state,run_state",
        [
            pytest.param({TASK_OWNERSHIP_VERSION_STATE_KEY: "new-owner"}, None, id="run_from_before_the_handoff"),
            pytest.param({}, {TASK_OWNERSHIP_VERSION_STATE_KEY: 7}, id="run_with_a_malformed_version"),
        ],
    )
    def test_refuses_a_run_of_another_owner(self, activity_environment, task_context, test_task, task_state, run_state):
        test_task.state = task_state
        test_task.save(update_fields=["state", "updated_at"])
        context = dataclasses.replace(task_context, state=run_state)

        with (
            patch(
                "products.tasks.backend.temporal.process_task.activities.provision_sandbox.get_sandbox_class_for_sandbox_id"
            ) as get_sandbox,
            pytest.raises(TaskInvalidStateError),
        ):
            async_to_sync(activity_environment.run)(
                inject_fresh_tokens_on_resume,
                InjectFreshTokensOnResumeInput(
                    context=context, sandbox_id="sandbox-abc", repository=context.repository
                ),
            )

        get_sandbox.assert_not_called()

    def test_read_only_run_resumes_on_a_read_only_token(self, activity_environment, test_task, sandbox):
        # A resume re-resolves credentials from scratch, so without this the read-only downscope
        # is dropped and the sandbox comes back with the write-capable installation token. The
        # repository is set here because that is the case a repo-pinned Signals scout resumes in.
        context = TaskProcessingContext(
            task_id=str(test_task.id),
            run_id=str(uuid.uuid4()),
            team_id=test_task.team_id,
            team_uuid=str(test_task.team.uuid),
            organization_id=str(test_task.team.organization_id),
            github_integration_id=123,
            repository=test_task.repository,
            distinct_id="distinct",
            state={"github_read_access": True, "repositories": [test_task.repository, "acme/second"]},
        )

        with (
            patch(
                "products.tasks.backend.temporal.process_task.activities.provision_sandbox.get_sandbox_class_for_sandbox_id",
                **{"return_value.get_by_id.return_value": sandbox},
            ),
            patch(
                "products.tasks.backend.temporal.process_task.activities.provision_sandbox.get_readonly_github_token",
                return_value="ghs_readonly",
            ) as resolve_readonly,
            patch(
                "products.tasks.backend.temporal.process_task.activities.provision_sandbox.get_sandbox_github_token"
            ) as resolve_full,
            patch(
                "products.tasks.backend.temporal.process_task.activities.provision_sandbox.create_oauth_access_token_for_run",
                return_value="oauth_new",
            ),
        ):
            async_to_sync(activity_environment.run)(
                inject_fresh_tokens_on_resume,
                InjectFreshTokensOnResumeInput(
                    context=context,
                    sandbox_id="sandbox-abc",
                    repository=context.repository,
                ),
            )

        resolve_readonly.assert_called_once_with(context.team_id, repositories=context.repositories)
        resolve_full.assert_not_called()
        # Both clones carry the token in their own `origin`, so both remotes are rewritten.
        rewritten = [c.args[0] for c in sandbox.execute.call_args_list if "x-access-token:ghs_readonly" in c.args[0]]
        assert len(rewritten) == 2
        assert any("acme/second" in command for command in rewritten)
        assert (
            GITHUB_ENV_FILE,
            b"GITHUB_TOKEN=ghs_readonly\x00GH_TOKEN=ghs_readonly\x00",
        ) in [call.args for call in sandbox.write_file.call_args_list]

    def test_clears_stale_github_credentials_when_integration_missing(self, activity_environment, test_task, sandbox):
        context = TaskProcessingContext(
            task_id=str(test_task.id),
            run_id=str(uuid.uuid4()),
            team_id=test_task.team_id,
            team_uuid=str(test_task.team.uuid),
            organization_id=str(test_task.team.organization_id),
            github_integration_id=None,
            repository=test_task.repository,
            distinct_id="distinct",
        )

        with (
            patch(
                "products.tasks.backend.temporal.process_task.activities.provision_sandbox.get_sandbox_class_for_sandbox_id",
                **{"return_value.get_by_id.return_value": sandbox},
            ),
            patch(
                "products.tasks.backend.temporal.process_task.activities.provision_sandbox.create_oauth_access_token_for_run",
                return_value="oauth_new",
            ),
        ):
            async_to_sync(activity_environment.run)(
                inject_fresh_tokens_on_resume,
                InjectFreshTokensOnResumeInput(
                    context=context,
                    sandbox_id="sandbox-abc",
                    repository=context.repository,
                ),
            )

        assert sandbox.execute.call_count == 5
        remote_command = next(
            call.args[0] for call in sandbox.execute.call_args_list if "git remote set-url origin" in call.args[0]
        )
        assert "https://github.com/" in remote_command
        assert "x-access-token" not in remote_command
        assert [call.args for call in sandbox.write_file.call_args_list] == [
            (GITHUB_ENV_FILE, b""),
            (GITHUB_ENV_FILE, b""),
            (OAUTH_ENV_FILE, b"POSTHOG_PERSONAL_API_KEY=oauth_new\x00"),
        ]

    def test_logs_warning_when_remote_url_update_fails(self, activity_environment, task_context, test_task, sandbox):
        sandbox.execute.side_effect = [
            ExecutionResult(stdout="", stderr="", exit_code=0),
            ExecutionResult(stdout="", stderr="", exit_code=0),
            ExecutionResult(stdout="", stderr="fatal: not a git repository", exit_code=128),
            ExecutionResult(stdout="", stderr="", exit_code=0),
            ExecutionResult(stdout="", stderr="", exit_code=0),
        ]

        with (
            patch(
                "products.tasks.backend.temporal.process_task.activities.provision_sandbox.get_sandbox_class_for_sandbox_id",
                **{"return_value.get_by_id.return_value": sandbox},
            ),
            patch(
                "products.tasks.backend.temporal.process_task.activities.provision_sandbox.get_sandbox_github_token",
                return_value="ghs_new",
            ),
            patch(
                "products.tasks.backend.temporal.process_task.activities.provision_sandbox.create_oauth_access_token_for_run",
                return_value="oauth_new",
            ),
        ):
            # Should not raise — warnings are non-fatal.
            async_to_sync(activity_environment.run)(
                inject_fresh_tokens_on_resume,
                InjectFreshTokensOnResumeInput(
                    context=task_context,
                    sandbox_id="sandbox-abc",
                    repository=task_context.repository,
                ),
            )

        assert sandbox.execute.call_count == 5
        assert sandbox.write_file.call_count == 3

    def test_failed_credential_scrub_marks_the_snapshot_unusable(self, activity_environment, task_context, sandbox):
        sandbox.execute.return_value = ExecutionResult(stdout="", stderr="invalid git config", exit_code=1)

        with (
            patch(
                "products.tasks.backend.temporal.process_task.activities.provision_sandbox.get_sandbox_class_for_sandbox_id",
                **{"return_value.get_by_id.return_value": sandbox},
            ),
            patch(
                "products.tasks.backend.temporal.process_task.activities.provision_sandbox.get_sandbox_github_token"
            ) as resolve_github,
        ):
            with pytest.raises(ResumeSnapshotCredentialScrubError):
                async_to_sync(activity_environment.run)(
                    inject_fresh_tokens_on_resume,
                    InjectFreshTokensOnResumeInput(context=task_context, sandbox_id="sandbox-abc", repository=None),
                )

        resolve_github.assert_not_called()

    def test_prepare_sandbox_injects_user_github_token_without_repository(
        self, activity_environment, team, user, settings, sandbox_ai_gateway, sandbox_jwt_key
    ):
        from products.tasks.backend.models import Task

        settings.SANDBOX_AI_GATEWAY_PRODUCTS = "slack_app"
        task = Task.objects.create(
            team=team,
            created_by=user,
            title="Repo-less Slack task",
            description="Clone later from chat",
            origin_product=Task.OriginProduct.SLACK,
        )
        task_run = task.create_run(
            extra_state={
                "interaction_origin": "slack",
                "pr_authorship_mode": "user",
                "slack_actor_user_id": user.id,
            }
        )
        context = TaskProcessingContext(
            task_id=str(task.id),
            run_id=str(task_run.id),
            team_id=task.team_id,
            team_uuid=str(task.team.uuid),
            organization_id=str(task.team.organization_id),
            github_integration_id=None,
            github_user_integration_id="user-integration-id",
            repository=None,
            origin_product=task.origin_product,
            distinct_id=user.distinct_id or "test-distinct-id",
            task_created_by_id=user.id,
            state=task_run.state,
        )

        with (
            patch(
                "products.tasks.backend.temporal.process_task.activities.provision_sandbox.get_sandbox_github_token",
                return_value="gho_user",
            ) as get_sandbox_github_token_mock,
            patch(
                "products.tasks.backend.temporal.process_task.activities.provision_sandbox.create_oauth_access_token_for_run",
                return_value="oauth_new",
            ),
        ):
            prepared = async_to_sync(activity_environment.run)(
                prepare_sandbox_for_repository,
                PrepareSandboxForRepositoryInput(context=context),
            )

        get_sandbox_github_token_mock.assert_called_once()
        assert get_sandbox_github_token_mock.call_args.kwargs["repository"] is None
        assert prepared.repository is None
        assert prepared.github_token == "gho_user"
        assert prepared.environment_variables["GITHUB_TOKEN"] == "gho_user"
        assert prepared.environment_variables["GH_TOKEN"] == "gho_user"
        assert prepared.environment_variables["POSTHOG_PERSONAL_API_KEY"] == "oauth_new"

    def test_prepare_sandbox_injects_team_github_token_without_repository(
        self, activity_environment, team, user, github_integration, settings, sandbox_ai_gateway, sandbox_jwt_key
    ):
        from products.tasks.backend.models import Task

        settings.SANDBOX_AI_GATEWAY_PRODUCTS = "slack_app"
        task = Task.objects.create(
            team=team,
            created_by=user,
            title="Repo-less Slack task",
            description="Clone later from chat",
            origin_product=Task.OriginProduct.SLACK,
            github_integration=github_integration,
        )
        task_run = task.create_run(
            extra_state={
                "interaction_origin": "slack",
                "pr_authorship_mode": "bot",
                "slack_actor_user_id": user.id,
            }
        )
        context = TaskProcessingContext(
            task_id=str(task.id),
            run_id=str(task_run.id),
            team_id=task.team_id,
            team_uuid=str(task.team.uuid),
            organization_id=str(task.team.organization_id),
            github_integration_id=github_integration.id,
            github_user_integration_id=None,
            repository=None,
            origin_product=task.origin_product,
            distinct_id=user.distinct_id or "test-distinct-id",
            task_created_by_id=user.id,
            state=task_run.state,
        )

        with (
            patch(
                "products.tasks.backend.temporal.process_task.activities.provision_sandbox.get_sandbox_github_token",
                return_value="ghs_team",
            ) as get_sandbox_github_token_mock,
            patch(
                "products.tasks.backend.temporal.process_task.activities.provision_sandbox.create_oauth_access_token_for_run",
                return_value="oauth_new",
            ),
        ):
            prepared = async_to_sync(activity_environment.run)(
                prepare_sandbox_for_repository,
                PrepareSandboxForRepositoryInput(context=context),
            )

        get_sandbox_github_token_mock.assert_called_once()
        assert get_sandbox_github_token_mock.call_args.kwargs["repository"] is None
        assert prepared.repository is None
        assert prepared.github_token == "ghs_team"
        assert prepared.environment_variables["GITHUB_TOKEN"] == "ghs_team"
        assert prepared.environment_variables["GH_TOKEN"] == "ghs_team"
        assert prepared.environment_variables["POSTHOG_PERSONAL_API_KEY"] == "oauth_new"

    @pytest.mark.parametrize("case", ["other_users_private_environment", "workflow_picked_shared_environment"])
    def test_build_environment_variables_ignores_sandbox_environment_secrets_the_run_may_not_use(
        self, task_context, test_task, test_task_run, settings, sandbox_ai_gateway, case
    ):
        other_user = User.objects.create_user(
            email="victim@example.com",
            first_name="Victim",
            password="password",
        )
        OrganizationMembership.objects.create(
            user=other_user,
            organization_id=test_task.team.organization_id,
        )
        sandbox_environment = SandboxEnvironment.objects.create(
            team=test_task.team,
            created_by=other_user,
            name="Victim's private env",
            private=case == "other_users_private_environment",
            environment_variables={"SECRET_KEY": "secret_value"},
        )
        if case == "workflow_picked_shared_environment":
            settings.SANDBOX_AI_GATEWAY_PRODUCTS = "workflows"
            test_task.profile = "workflow"
            test_task.save(update_fields=["profile"])
        state = {"sandbox_environment_id": str(sandbox_environment.id)}
        test_task_run.state = state
        test_task_run.save(update_fields=["state"])
        task_context.state = state

        with (
            patch(
                "products.tasks.backend.temporal.process_task.activities.provision_sandbox.get_sandbox_api_url",
                return_value="https://sandbox.example.com",
            ),
            patch(
                "products.tasks.backend.temporal.process_task.activities.provision_sandbox.get_sandbox_jwt_public_key",
                return_value="jwt-public-key",
            ),
            patch(
                "products.tasks.backend.temporal.process_task.activities.provision_sandbox.get_git_identity_env_vars",
                return_value={},
            ),
        ):
            environment_variables = _build_environment_variables(task_context, test_task, "", "oauth_new")

        assert environment_variables["POSTHOG_PERSONAL_API_KEY"] == "oauth_new"
        assert environment_variables["POSTHOG_API_URL"] == "https://sandbox.example.com"
        assert environment_variables["POSTHOG_TASK_ID"] == str(test_task.id)
        assert environment_variables["POSTHOG_TASK_RUN_ID"] == str(test_task_run.id)
        assert "SECRET_KEY" not in environment_variables
