import pytest
from unittest.mock import patch

from asgiref.sync import async_to_sync
from temporalio.testing import ActivityEnvironment

from products.wizard.backend.facade import api as wizard_facade
from products.wizard.backend.facade.contracts import CreateWizardRunInput, GitRepositoryWorkspace
from products.wizard.backend.facade.enums import WizardRunEnvironment, WizardRunOutcome, WizardRunStatus
from products.wizard.backend.logic.workers.service import WizardExecutionRequest, WizardExecutionResult
from products.wizard.backend.temporal.activities.execution import execute_wizard
from products.wizard.backend.temporal.contracts import PreparedGitRepositoryWorkspace, WizardExecutionActivityResult


async def _run_execute_wizard(input: PreparedGitRepositoryWorkspace) -> WizardExecutionActivityResult:
    return await ActivityEnvironment().run(execute_wizard, input)


@pytest.mark.django_db(transaction=True)
def test_execute_wizard_uses_persisted_program_snapshot(team, user) -> None:
    registry_payload = {
        "version": 1,
        "programs": [
            {
                "id": "web-analytics-audit",
                "name": "Web analytics audit",
                "description": "Audit a project's web analytics setup",
                "wizard_version": "2.60.0",
                "command": ["audit", "web-analytics"],
                "tags": ["audit", "web-analytics"],
                "required_programs": ["posthog-integration"],
                "supported_environments": ["cloud"],
                "context_mill_version": "1.59.0",
            }
        ],
    }
    with (
        patch("posthoganalytics.get_feature_flag_payload", return_value=registry_payload),
        patch(
            "products.wizard.backend.logic.runs.repository_access.repo_selection.resolve_team_github_integration_id",
            return_value=123,
        ),
        patch(
            "products.wizard.backend.logic.runs.repository_access.repo_selection.repository_accessible_via_integration",
            return_value=True,
        ),
        patch("products.wizard.backend.logic.runs.lifecycle.dispatch_created_cloud_wizard_run_to_temporal_worker"),
    ):
        run = wizard_facade.create_run(
            CreateWizardRunInput(
                team_id=team.id,
                created_by_id=user.id,
                environment=WizardRunEnvironment.CLOUD,
                idempotency_key="test-cloud-execution",
                workspace=GitRepositoryWorkspace(repository="posthog/posthog"),
                program_id="web-analytics-audit",
                wizard_version="2.60.0",
            )
        )

    workspace = PreparedGitRepositoryWorkspace(
        team_id=team.id,
        run_id=run.id,
        sandbox_id="worker-id",
        repository="posthog/posthog",
        root_path="/tmp/workspace/repos/posthog/posthog",
        github_integration_id=456,
    )
    with (
        patch("posthoganalytics.get_feature_flag_payload", side_effect=AssertionError("registry was re-evaluated")),
        patch(
            "products.wizard.backend.temporal.activities.execution.cloud_worker.execute_wizard",
            return_value=WizardExecutionResult(),
        ) as execute,
    ):
        result = async_to_sync(_run_execute_wizard)(workspace)

    assert result == WizardExecutionActivityResult(run_completed=False)
    assert wizard_facade.get_run(team.id, run.id).status == WizardRunStatus.CREATED

    execute.assert_called_once_with(
        WizardExecutionRequest(
            sandbox_id="worker-id",
            workspace_path="/tmp/workspace/repos/posthog/posthog",
            team_id=team.id,
            wizard_version="2.60.0",
            program_command=("audit", "web-analytics"),
            context_mill_version="1.59.0",
        )
    )


@pytest.mark.django_db(transaction=True)
def test_execute_wizard_completes_a_run_with_nothing_to_set_up(team, user) -> None:
    with (
        patch(
            "products.wizard.backend.logic.runs.repository_access.repo_selection.resolve_team_github_integration_id",
            return_value=123,
        ),
        patch(
            "products.wizard.backend.logic.runs.repository_access.repo_selection.repository_accessible_via_integration",
            return_value=True,
        ),
        patch("products.wizard.backend.logic.runs.lifecycle.dispatch_created_cloud_wizard_run_to_temporal_worker"),
    ):
        run = wizard_facade.create_run(
            CreateWizardRunInput(
                team_id=team.id,
                created_by_id=user.id,
                environment=WizardRunEnvironment.CLOUD,
                idempotency_key="test-nothing-to-set-up",
                workspace=GitRepositoryWorkspace(repository="posthog/posthog"),
                program_id="posthog-integration",
            )
        )
    wizard_facade.update_run_status(team.id, run.id, WizardRunStatus.RUNNING)
    workspace = PreparedGitRepositoryWorkspace(
        team_id=team.id,
        run_id=run.id,
        sandbox_id="worker-id",
        repository="posthog/posthog",
        root_path="/tmp/workspace/repos/posthog/posthog",
        github_integration_id=456,
    )

    with (
        patch(
            "products.wizard.backend.temporal.activities.execution.cloud_worker.execute_wizard",
            return_value=WizardExecutionResult(
                outcome=WizardRunOutcome.NOTHING_TO_SET_UP, outcome_reason="unsupported-framework"
            ),
        ),
        patch("products.wizard.backend.temporal.activities.execution.worker_lifecycle.record_worker_usage"),
    ):
        result = async_to_sync(_run_execute_wizard)(workspace)

    finished = wizard_facade.get_run(team.id, run.id)
    assert result == WizardExecutionActivityResult(run_completed=True)
    assert finished.status == WizardRunStatus.COMPLETED
    assert finished.error_code is None
    assert finished.outcome == WizardRunOutcome.NOTHING_TO_SET_UP
    assert finished.outcome_reason == "unsupported-framework"
