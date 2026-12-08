import json
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from django.apps import apps
from django.test import override_settings
from django.utils import timezone

from asgiref.sync import async_to_sync
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from structlog.testing import capture_logs
from temporalio.contrib.opentelemetry import OpenTelemetryInterceptor
from temporalio.exceptions import ApplicationError, ApplicationErrorCategory, CancelledError
from temporalio.testing import ActivityEnvironment
from temporalio.worker import ActivityInboundInterceptor, ExecuteActivityInput

from posthog.models.github_integration_base import GitHubIntegrationError

from products.wizard.backend.facade import api as wizard_facade
from products.wizard.backend.facade.contracts import (
    CreateWizardRunInput,
    GitRepositoryWorkspace,
    WizardRunDTO,
    WizardRunGitDiffArtifactDTO,
    WizardRunNotebookArtifactDTO,
    WizardRunPullRequestArtifactDTO,
    WizardRunSpendProjectionArtifactDTO,
    WizardSpendRange,
)
from products.wizard.backend.facade.enums import (
    WizardAppPickedBy,
    WizardRunArtifactType,
    WizardRunEnvironment,
    WizardRunStage,
    WizardRunStatus,
    WizardWorkspaceType,
)
from products.wizard.backend.logic.workers import store as worker_store
from products.wizard.backend.logic.workers.contracts import RepositoryPullRequest, WizardWorkerResourceUsage
from products.wizard.backend.logic.workers.service import (
    GitRepositoryCloneRequest,
    GitRepositoryHandoffRequest,
    WizardExecutionRequest,
    WizardWorkerExecutionError,
    WizardWorkerProvisioning,
    WizardWorkerProvisionRequest,
    WizardWorkerResult,
    WizardWorkerTimeoutError,
)
from products.wizard.backend.logic.workers.wizard_error_output import WizardErrorLine
from products.wizard.backend.temporal.activities.errors import (
    WIZARD_REPOSITORY_ACCESS_ERROR_TYPE,
    WIZARD_WORKER_EXECUTION_ERROR_TYPE,
    WIZARD_WORKER_TIMEOUT_ERROR_TYPE,
)
from products.wizard.backend.temporal.activities.execution import discover_apps, execute_wizard, settle_app_selection
from products.wizard.backend.temporal.activities.handoff import create_run_artifacts
from products.wizard.backend.temporal.activities.local_package import prepare_local_wizard
from products.wizard.backend.temporal.activities.workspace import clone_repository, provision_worker
from products.wizard.backend.temporal.contracts import (
    PreparedGitRepositoryWorkspace,
    ProvisionedWizardWorker,
    WizardAppSelectionStep,
    WizardRunActivityInput,
)


def _create_cloud_run(
    team_id: int,
    user_id: int,
    *,
    program_id: str = "posthog-integration",
    registry_payload: object = None,
    branch: str | None = None,
    wizard_version: str | None = None,
    takes_default_app: bool = False,
) -> WizardRunDTO:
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
    ):
        return wizard_facade.create_run(
            CreateWizardRunInput(
                team_id=team_id,
                created_by_id=user_id,
                environment=WizardRunEnvironment.CLOUD,
                idempotency_key="test-cloud-activity",
                workspace=GitRepositoryWorkspace(repository="posthog/posthog", branch=branch),
                program_id=program_id,
                wizard_version=wizard_version,
                takes_default_app=takes_default_app,
            )
        )


def _worker(run: WizardRunDTO) -> ProvisionedWizardWorker:
    return ProvisionedWizardWorker(
        team_id=run.team_id,
        run_id=run.id,
        sandbox_id="worker-id",
        workspace_type=WizardWorkspaceType.GIT_REPOSITORY,
    )


def _provisioning() -> WizardWorkerProvisioning:
    return WizardWorkerProvisioning(
        sandbox_id="worker-id",
        resource_usage=WizardWorkerResourceUsage(
            cpu_cores=2,
            memory_gb=4,
            disk_size_gb=16,
            ttl_seconds=4500,
            ttl_expires_at=timezone.now() + timedelta(seconds=4500),
        ),
    )


def _workspace(run: WizardRunDTO) -> PreparedGitRepositoryWorkspace:
    return PreparedGitRepositoryWorkspace(
        team_id=run.team_id,
        run_id=run.id,
        sandbox_id="worker-id",
        repository="posthog/posthog",
        root_path="/tmp/workspace/repos/posthog/posthog",
        github_integration_id=456,
    )


async def _run_provision_worker(input: WizardRunActivityInput) -> ProvisionedWizardWorker:
    return await ActivityEnvironment().run(provision_worker, input)


async def _run_clone_repository(input: ProvisionedWizardWorker) -> PreparedGitRepositoryWorkspace:
    return await ActivityEnvironment().run(clone_repository, input)


async def _run_prepare_local_wizard(input: ProvisionedWizardWorker) -> None:
    await ActivityEnvironment().run(prepare_local_wizard, input)


async def _run_activity(activity: Callable[[Any], Any], input: object) -> Any:
    return await ActivityEnvironment().run(activity, input)


async def _run_execute_wizard(input: PreparedGitRepositoryWorkspace) -> None:
    await ActivityEnvironment().run(execute_wizard, input)


async def _invoke_activity(input: ExecuteActivityInput) -> None:
    await input.fn(*input.args)


async def _run_traced_execute_wizard(input: PreparedGitRepositoryWorkspace) -> None:
    downstream = MagicMock(spec=ActivityInboundInterceptor)
    downstream.execute_activity = AsyncMock(side_effect=_invoke_activity)
    interceptor = OpenTelemetryInterceptor(add_temporal_spans=True).intercept_activity(downstream)
    await ActivityEnvironment().run(
        interceptor.execute_activity,
        ExecuteActivityInput(fn=execute_wizard, args=[input], executor=None, headers={}),
    )


async def _run_create_run_artifacts(input: PreparedGitRepositoryWorkspace) -> None:
    await ActivityEnvironment().run(create_run_artifacts, input)


@pytest.mark.django_db(transaction=True)
def test_provision_worker_uses_persisted_run_identity(team, user) -> None:
    run = _create_cloud_run(team.id, user.id)

    with patch(
        "products.wizard.backend.temporal.activities.workspace.cloud_worker.provision_wizard_worker",
        return_value=_provisioning(),
    ) as provision:
        result = async_to_sync(_run_provision_worker)(WizardRunActivityInput(team_id=team.id, run_id=run.id))

    assert result == _worker(run)
    persisted_run = wizard_facade.get_run(team.id, run.id)
    assert persisted_run.status == WizardRunStatus.RUNNING
    assert persisted_run.stage == "provisioning"
    provision.assert_called_once_with(
        WizardWorkerProvisionRequest(team_id=team.id, created_by_id=user.id, run_id=run.id)
    )

    worker_record = apps.get_model("wizard", "WizardWorker").objects.for_team(team.id).get(run_id=run.id)
    assert worker_record.sandbox_id == "worker-id"
    assert worker_record.cleanup_status == "active"
    assert worker_record.resource_usage is not None
    assert worker_record.resource_usage["cpu_cores"] == 2.0

    provision.reset_mock()
    repeated = async_to_sync(_run_provision_worker)(WizardRunActivityInput(team_id=team.id, run_id=run.id))

    assert repeated == result
    provision.assert_not_called()


@pytest.mark.parametrize("branch", [None, "release/next"])
@pytest.mark.django_db(transaction=True)
def test_clone_repository_rechecks_access_before_preparing_workspace(team, user, branch: str | None) -> None:
    run = _create_cloud_run(team.id, user.id, branch=branch)
    worker = _worker(run)

    with (
        patch(
            "products.wizard.backend.logic.runs.repository_access.repo_selection.resolve_team_github_integration_id",
            return_value=456,
        ) as resolve_integration,
        patch(
            "products.wizard.backend.logic.runs.repository_access.repo_selection.repository_accessible_via_integration",
            return_value=True,
        ) as repository_accessible,
        patch(
            "products.wizard.backend.temporal.activities.workspace.cloud_worker.clone_repository",
            return_value="/tmp/workspace/repos/posthog/posthog",
        ) as clone,
    ):
        result = async_to_sync(_run_clone_repository)(worker)

    assert result == replace(_workspace(run), base_branch=branch)
    assert wizard_facade.get_run(team.id, run.id).stage == "preparing_workspace"
    resolve_integration.assert_called_once_with(team.id)
    repository_accessible.assert_called_once_with(team.id, 456, "posthog/posthog")
    clone.assert_called_once_with(
        GitRepositoryCloneRequest(
            sandbox_id=worker.sandbox_id,
            team_id=team.id,
            github_integration_id=456,
            repository="posthog/posthog",
            branch=branch,
        )
    )


@override_settings(DEBUG=True, LOCAL_WIZARD_ROOT="/tmp/posthog-wizard")
def test_prepare_local_wizard_uses_configured_source() -> None:
    worker = ProvisionedWizardWorker(
        team_id=7,
        run_id=uuid4(),
        sandbox_id="worker-id",
        workspace_type=WizardWorkspaceType.GIT_REPOSITORY,
        use_local_wizard_source=True,
    )

    with patch(
        "products.wizard.backend.temporal.activities.local_package.cloud_worker.prepare_local_wizard"
    ) as prepare:
        async_to_sync(_run_prepare_local_wizard)(worker)

    prepare.assert_called_once_with(worker.sandbox_id, Path("/tmp/posthog-wizard").resolve())


@pytest.mark.django_db(transaction=True)
def test_clone_repository_rejects_access_revoked_after_creation(team, user) -> None:
    run = _create_cloud_run(team.id, user.id)

    with (
        patch(
            "products.wizard.backend.logic.runs.repository_access.repo_selection.resolve_team_github_integration_id",
            return_value=None,
        ),
        patch("products.wizard.backend.temporal.activities.workspace.cloud_worker.clone_repository") as clone,
        pytest.raises(ApplicationError) as error,
    ):
        async_to_sync(_run_clone_repository)(_worker(run))

    assert error.value.type == WIZARD_REPOSITORY_ACCESS_ERROR_TYPE
    assert error.value.non_retryable is True
    clone.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_clone_repository_keeps_transient_clone_failure_retryable(team, user) -> None:
    run = _create_cloud_run(team.id, user.id)

    with (
        patch(
            "products.wizard.backend.logic.runs.repository_access.repo_selection.resolve_team_github_integration_id",
            return_value=456,
        ),
        patch(
            "products.wizard.backend.logic.runs.repository_access.repo_selection.repository_accessible_via_integration",
            return_value=True,
        ),
        patch(
            "products.wizard.backend.temporal.activities.workspace.cloud_worker.clone_repository",
            side_effect=WizardWorkerExecutionError("repository clone", 128),
        ),
        pytest.raises(ApplicationError) as error,
    ):
        async_to_sync(_run_clone_repository)(_worker(run))

    assert error.value.type == WIZARD_WORKER_EXECUTION_ERROR_TYPE
    assert not error.value.non_retryable


@pytest.mark.parametrize(
    "worker_error, error_type, non_retryable",
    (
        (WizardWorkerTimeoutError(), WIZARD_WORKER_TIMEOUT_ERROR_TYPE, True),
        (
            WizardWorkerExecutionError("execution", 1, detail="fake-wizard-api-key-for-test"),
            WIZARD_WORKER_EXECUTION_ERROR_TYPE,
            True,
        ),
        (
            WizardWorkerExecutionError(
                "execution",
                1,
                wizard_error=WizardErrorLine(code="PHW_DETECT_NO_POSTHOG_SDK", message="Missing SDK"),
            ),
            "PHW_DETECT_NO_POSTHOG_SDK",
            True,
        ),
        (RuntimeError("fake-wizard-api-key-for-test"), "RuntimeError", False),
        (
            ApplicationError(
                "fake-wizard-api-key-for-test",
                {"credential": "fake-wizard-api-key-for-test"},
                type="ProviderUnavailable",
                next_retry_delay=timedelta(seconds=10),
                category=ApplicationErrorCategory.BENIGN,
            ),
            "ProviderUnavailable",
            False,
        ),
    ),
)
def test_execute_wizard_maps_worker_error(worker_error: Exception, error_type: str, non_retryable: bool) -> None:
    workspace = PreparedGitRepositoryWorkspace(
        team_id=7,
        run_id=uuid4(),
        sandbox_id="worker-id",
        repository="posthog/posthog",
        root_path="/tmp/workspace/repos/posthog/posthog",
        github_integration_id=456,
    )

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    with (
        patch("temporalio.contrib.opentelemetry._otel_interceptor.get_tracer", provider.get_tracer),
        patch("products.wizard.backend.temporal.activities.execution.wizard_facade.update_run_stage"),
        patch("products.wizard.backend.temporal.activities.execution.wizard_facade.get_run") as get_run,
        patch(
            "products.wizard.backend.temporal.activities.execution.cloud_worker.execute_wizard",
            side_effect=worker_error,
        ) as execute,
        pytest.raises(ApplicationError) as error,
        capture_logs() as logs,
    ):
        get_run.return_value.program.command = ()
        get_run.return_value.program.wizard_version = "2.60.0"
        get_run.return_value.program.context_mill_version = None
        get_run.return_value.app_selection = None
        async_to_sync(_run_traced_execute_wizard)(workspace)

    provider.shutdown()

    execute.assert_called_once_with(
        WizardExecutionRequest(
            sandbox_id=workspace.sandbox_id,
            workspace_path=workspace.root_path,
            team_id=workspace.team_id,
            wizard_version="2.60.0",
            program_command=(),
            reuse_install=True,
        )
    )
    assert error.value.type == error_type
    assert error.value.non_retryable is non_retryable
    assert error.value.message == "Wizard activity failed."
    assert error.value.__cause__ is None
    assert error.value.__context__ is None
    assert not error.value.details
    failure_logs = [log for log in logs if log["event"] == "wizard_execution_failed"]
    if isinstance(worker_error, WizardWorkerExecutionError):
        assert len(failure_logs) == 1
        expected_error = worker_error.wizard_error
        assert failure_logs[0]["log_level"] == "warning"
        assert failure_logs[0]["wizard_error_code"] == (expected_error.code if expected_error else None)
        assert failure_logs[0]["wizard_error_message"] == (expected_error.message if expected_error else None)
    else:
        assert not failure_logs
    assert "fake-wizard-api-key-for-test" not in str(logs)
    if isinstance(worker_error, ApplicationError):
        assert error.value.next_retry_delay == worker_error.next_retry_delay
        assert error.value.category == worker_error.category

    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert span.name.startswith("RunActivity:")
    if not isinstance(worker_error, ApplicationError) or worker_error.category != ApplicationErrorCategory.BENIGN:
        assert span.status.status_code == StatusCode.ERROR
    assert span.events
    assert "fake-wizard-api-key-for-test" not in span.to_json()


DISCOVERY_RESULT: dict[str, Any] = {
    "program_id": "posthog-integration",
    "selection": {
        "apps": [
            {
                "path": ".",
                "framework": None,
                "framework_name": None,
                "eligible": False,
                "exclusion_reason": "workspace-root",
                "exclusion_label": "The workspace root",
                "is_main_app": False,
                "pickable": False,
                "is_run_app": True,
            },
            {
                "path": "apps/web",
                "framework": "nextjs",
                "framework_name": "Next.js",
                "eligible": True,
                "exclusion_reason": None,
                "exclusion_label": None,
                "is_main_app": True,
                "pickable": False,
                "is_run_app": False,
            },
        ],
        "default_app": "apps/web",
        "has_choice": True,
    },
    "nothing_to_set_up": None,
}


@pytest.mark.django_db(transaction=True)
def test_discover_apps_fails_a_run_on_a_release_without_the_step(team, user) -> None:
    run = _create_cloud_run(team.id, user.id, wizard_version="3.1.0")

    with (
        patch("products.wizard.backend.temporal.activities.execution.cloud_worker.discover_apps") as discover,
        pytest.raises(ApplicationError) as error,
    ):
        async_to_sync(_run_activity)(discover_apps, _workspace(run))

    discover.assert_not_called()
    assert error.value.type == WIZARD_WORKER_EXECUTION_ERROR_TYPE
    assert error.value.non_retryable is True


@pytest.mark.django_db(transaction=True)
def test_a_run_that_takes_the_default_app_does_not_wait_for_a_pick(team, user) -> None:
    run = _create_cloud_run(team.id, user.id, takes_default_app=True)

    with patch(
        "products.wizard.backend.temporal.activities.execution.cloud_worker.discover_apps",
        return_value=DISCOVERY_RESULT,
    ):
        step = async_to_sync(_run_activity)(discover_apps, _workspace(run))
    selection = wizard_facade.get_run(team.id, run.id).app_selection

    assert step == WizardAppSelectionStep()
    assert selection is not None
    assert selection.expires_at is None
    assert selection.selected_app == "apps/web"
    assert selection.picked_by == WizardAppPickedBy.DEFAULT


@pytest.mark.django_db(transaction=True)
def test_the_run_works_in_the_app_its_creator_picked(team, user) -> None:
    run = _create_cloud_run(team.id, user.id)
    workspace = replace(_workspace(run), use_local_wizard_source=True)

    with patch(
        "products.wizard.backend.temporal.activities.execution.cloud_worker.discover_apps",
        return_value=DISCOVERY_RESULT,
    ):
        asked = async_to_sync(_run_activity)(discover_apps, workspace)
    waiting = wizard_facade.get_run(team.id, run.id)
    with patch("products.wizard.backend.temporal.client.signal_app_picked"):
        wizard_facade.answer_app_selection(team.id, run.id, ".")
    settled = async_to_sync(_run_activity)(settle_app_selection, WizardRunActivityInput(team_id=team.id, run_id=run.id))
    with patch("products.wizard.backend.temporal.activities.execution.cloud_worker.execute_wizard") as execute:
        async_to_sync(_run_execute_wizard)(workspace)

    assert asked == WizardAppSelectionStep(waits=True)
    assert waiting.stage == WizardRunStage.SELECTING_APP
    assert waiting.app_selection is not None and waiting.app_selection.expires_at is not None
    assert settled == WizardAppSelectionStep()
    assert execute.call_args.args[0].app == "."
    assert execute.call_args.args[0].reuse_install is True


@pytest.mark.django_db(transaction=True)
def test_discover_apps_fails_the_step_for_a_result_it_cannot_read(team, user) -> None:
    run = _create_cloud_run(team.id, user.id)
    workspace = replace(_workspace(run), use_local_wizard_source=True)
    result = {**DISCOVERY_RESULT, "selection": {**DISCOVERY_RESULT["selection"], "default_app": "../outside"}}

    with (
        patch(
            "products.wizard.backend.temporal.activities.execution.cloud_worker.discover_apps",
            return_value=result,
        ),
        pytest.raises(ApplicationError) as error,
    ):
        async_to_sync(_run_activity)(discover_apps, workspace)

    assert error.value.type == WIZARD_WORKER_EXECUTION_ERROR_TYPE
    assert error.value.non_retryable is True
    assert wizard_facade.get_run(team.id, run.id).app_selection is None


def test_execute_wizard_preserves_cancellation() -> None:
    workspace = PreparedGitRepositoryWorkspace(
        team_id=7,
        run_id=uuid4(),
        sandbox_id="worker-id",
        repository="posthog/posthog",
        root_path="/tmp/workspace/repos/posthog/posthog",
        github_integration_id=456,
    )
    cancellation = CancelledError("Activity cancelled")
    with (
        patch(
            "products.wizard.backend.temporal.activities.execution.wizard_facade.update_run_stage",
            side_effect=cancellation,
        ),
        pytest.raises(CancelledError) as error,
    ):
        async_to_sync(_run_execute_wizard)(workspace)

    assert error.value is cancellation


@pytest.mark.parametrize(
    "handoff_error, error_type, non_retryable, logged",
    (
        (
            WizardWorkerExecutionError(
                "publishing", 1, "GitHub signed commit failed with status code 502.", retryable=True
            ),
            WIZARD_WORKER_EXECUTION_ERROR_TYPE,
            False,
            {"stage": "publishing", "exit_code": 1},
        ),
        (
            WizardWorkerExecutionError("publishing", 1, "Could not read staged file 'fake-wizard-api-key-for-test'."),
            WIZARD_WORKER_EXECUTION_ERROR_TYPE,
            True,
            {"stage": "publishing", "exit_code": 1},
        ),
        (
            WizardWorkerExecutionError("diff capture", 1, detail="fake-wizard-api-key-for-test"),
            WIZARD_WORKER_EXECUTION_ERROR_TYPE,
            True,
            {"stage": "diff capture", "exit_code": 1},
        ),
        (
            GitHubIntegrationError("fake-wizard-api-key-for-test", status_code=503),
            "GitHubIntegrationError",
            False,
            {"stage": None, "status_code": 503},
        ),
    ),
)
def test_create_run_artifacts_retries_only_transient_failures_and_logs_the_step(
    handoff_error: Exception, error_type: str, non_retryable: bool, logged: dict[str, object]
) -> None:
    workspace = PreparedGitRepositoryWorkspace(
        team_id=7,
        run_id=uuid4(),
        sandbox_id="worker-id",
        repository="posthog/posthog",
        root_path="/tmp/workspace/repos/posthog/posthog",
        github_integration_id=456,
    )

    with (
        patch("products.wizard.backend.temporal.activities.handoff.wizard_facade.update_run_stage"),
        patch(
            "products.wizard.backend.temporal.activities.handoff.cloud_worker.create_git_repository_handoff",
            side_effect=handoff_error,
        ),
        pytest.raises(ApplicationError) as error,
        capture_logs() as logs,
    ):
        async_to_sync(_run_create_run_artifacts)(workspace)

    assert error.value.type == error_type
    assert error.value.non_retryable is non_retryable
    assert error.value.message == "Wizard activity failed."
    failure_logs = [log for log in logs if log["event"] == "wizard_handoff_failed"]
    assert len(failure_logs) == 1
    assert failure_logs[0]["log_level"] == "warning"
    assert failure_logs[0]["retryable"] is not non_retryable
    assert {key: failure_logs[0][key] for key in logged} == logged
    assert "fake-wizard-api-key-for-test" not in str(logs)


def _result_file(**fields: object) -> bytes:
    saving = {
        "id": "replay-sampling",
        "title": "Record half of the sessions",
        "billing_type": "session_replay",
        "unit": "recordings",
        "before": 20000,
        "after": {"low": 10000, "high": 10000},
        "evidence": "Half of the recordings are under 10 seconds",
        "tradeoff": "Fewer replays for support",
        "effort": "setting",
        "fixed_in": "notebook",
    }
    return json.dumps(
        {"version": 1, "notebook_short_id": "abc123", "dashboard_ids": [4], "insight_ids": [], "savings": [saving]}
        | fields
    ).encode()


_BILLING = {
    "projected_total_amount_usd": "140.00",
    "products": [
        {
            "type": "session_replay",
            "tiers": [
                {"unit_amount_usd": "0", "up_to": 1000},
                {"unit_amount_usd": "0.01", "up_to": 10000},
                {"unit_amount_usd": "0.005", "up_to": None},
            ],
            "projected_usage": 20000,
        }
    ],
}


@pytest.mark.parametrize(
    "result_file,billing,result_artifact_types,skipped",
    [
        pytest.param(None, None, set(), None, id="no_result_file"),
        pytest.param(
            _result_file(),
            _BILLING,
            {WizardRunArtifactType.NOTEBOOK, WizardRunArtifactType.SPEND_PROJECTION},
            None,
            id="notebook_and_priced_projection",
        ),
        pytest.param(
            _result_file(),
            None,
            {WizardRunArtifactType.NOTEBOOK},
            (WizardRunArtifactType.SPEND_PROJECTION, "billing_unavailable"),
            id="notebook_without_billing",
        ),
        pytest.param(
            _result_file(version=2),
            _BILLING,
            set(),
            (WizardRunArtifactType.NOTEBOOK, "The result file has an unsupported version"),
            id="unsupported_result_file",
        ),
    ],
)
@pytest.mark.django_db(transaction=True)
@patch("products.wizard.backend.logic.artifacts.service.object_storage.write")
def test_create_run_artifacts_persists_git_diff_pull_request_and_result_file(
    _write: MagicMock,
    team,
    user,
    result_file: bytes | None,
    billing: dict | None,
    result_artifact_types: set[WizardRunArtifactType],
    skipped: tuple[WizardRunArtifactType, str] | None,
) -> None:
    run = _create_cloud_run(team.id, user.id)
    worker_store.record_provisioned_worker(team.id, run.id, _provisioning())
    wizard_facade.update_run_status(team.id, run.id, WizardRunStatus.RUNNING)
    workspace = _workspace(run)
    diff = b"diff --git a/a b/a\n"
    pull_request = RepositoryPullRequest(
        repository=workspace.repository,
        number=123,
        url="https://github.com/posthog/posthog/pull/123",
        head_branch="posthog/wizard-123",
        base_branch="master",
    )

    with (
        patch(
            "products.wizard.backend.temporal.activities.handoff.cloud_worker.create_git_repository_handoff",
            return_value=WizardWorkerResult(diff=diff, pull_request=pull_request, result_file=result_file),
        ) as handoff,
        patch("products.wizard.backend.logic.workers.service.get_sandbox_class") as sandbox_class,
        patch(
            "products.wizard.backend.logic.artifacts.spend_projection._get_organization_billing", return_value=billing
        ),
        capture_logs() as logs,
    ):
        sandbox = sandbox_class.return_value.get_by_id.return_value
        sandbox.read_cpu_usage_usec.return_value = 1_000_000
        sandbox.read_billed_cpu_usage_usec.return_value = 2_000_000
        async_to_sync(_run_create_run_artifacts)(workspace)

    handoff.assert_called_once_with(
        GitRepositoryHandoffRequest(
            team_id=workspace.team_id,
            run_id=workspace.run_id,
            sandbox_id=workspace.sandbox_id,
            workspace_path=workspace.root_path,
            github_integration_id=workspace.github_integration_id,
            repository=workspace.repository,
        )
    )
    artifacts = wizard_facade.list_run_artifacts(team.id, run.id)
    assert {artifact.artifact_type for artifact in artifacts} == {
        WizardRunArtifactType.GIT_DIFF,
        WizardRunArtifactType.PULL_REQUEST,
        *result_artifact_types,
    }
    git_diff_artifact = next(artifact for artifact in artifacts if isinstance(artifact, WizardRunGitDiffArtifactDTO))
    assert git_diff_artifact.size_bytes == len(diff)
    pull_request_artifact = next(
        artifact for artifact in artifacts if isinstance(artifact, WizardRunPullRequestArtifactDTO)
    )
    assert pull_request_artifact.url == pull_request.url
    assert pull_request_artifact.number == pull_request.number
    for artifact in artifacts:
        if isinstance(artifact, WizardRunNotebookArtifactDTO):
            assert (artifact.short_id, artifact.dashboard_ids) == ("abc123", (4,))
        if isinstance(artifact, WizardRunSpendProjectionArtifactDTO):
            assert artifact.saving_monthly == WizardSpendRange(low=50, high=50)
            assert artifact.items[0].fixed_in == "notebook"
    skipped_logs = [log for log in logs if log["event"] == "wizard_artifact_skipped"]
    assert [(log["artifact_type"], log["reason"]) for log in skipped_logs] == (
        [(skipped[0].value, skipped[1])] if skipped else []
    )
    assert wizard_facade.get_run(team.id, run.id).status == WizardRunStatus.COMPLETED
    worker = apps.get_model("wizard", "WizardWorker").objects.for_team(team.id).get(run_id=run.id)
    assert worker.resource_usage is not None
    assert worker.resource_usage["provider_cpu_usage_usec"] == 1_000_000
    assert worker.resource_usage["provider_billed_cpu_usage_usec"] == 2_000_000
