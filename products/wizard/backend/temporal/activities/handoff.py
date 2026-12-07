from temporalio import activity
from temporalio.exceptions import ApplicationError, CancelledError

from posthog.temporal.common.utils import asyncify

from products.wizard.backend.facade import api as wizard_facade
from products.wizard.backend.facade.contracts import CreateNotebookArtifactInput, CreatePullRequestArtifactInput
from products.wizard.backend.facade.enums import WizardRunArtifactType, WizardRunStage, WizardRunStatus
from products.wizard.backend.logic.artifacts.program_result import InvalidProgramResultError, parse_program_result
from products.wizard.backend.logic.artifacts.spend_projection import UnpriceableSpendError, build_spend_projection
from products.wizard.backend.logic.workers import (
    lifecycle as worker_lifecycle,
    service as cloud_worker,
)
from products.wizard.backend.logic.workers.service import GitRepositoryHandoffRequest
from products.wizard.backend.observability.service import wizard_observability
from products.wizard.backend.observability.tracing import annotate_run_span, wizard_span
from products.wizard.backend.temporal.activities.errors import (
    WIZARD_WORKER_EXECUTION_ERROR_TYPE,
    sanitize_activity_errors,
)
from products.wizard.backend.temporal.activities.lifecycle import transition_cloud_run
from products.wizard.backend.temporal.contracts import PreparedGitRepositoryWorkspace


@activity.defn(name="wizard_create_run_artifacts")
@asyncify
@sanitize_activity_errors
def create_run_artifacts(input: PreparedGitRepositoryWorkspace) -> None:
    annotate_run_span(input.team_id, input.run_id)
    wizard_facade.update_run_stage(input.team_id, input.run_id, WizardRunStage.CREATING_ARTIFACTS)
    try:
        result = cloud_worker.create_git_repository_handoff(
            GitRepositoryHandoffRequest(
                team_id=input.team_id,
                run_id=input.run_id,
                sandbox_id=input.sandbox_id,
                workspace_path=input.root_path,
                github_integration_id=input.github_integration_id,
                repository=input.repository,
                base_branch=input.base_branch,
            )
        )
    except cloud_worker.WizardWorkerExecutionError as error:
        wizard_observability.handoff_failed(
            input.team_id,
            input.run_id,
            error_type=WIZARD_WORKER_EXECUTION_ERROR_TYPE,
            retryable=error.retryable,
            stage=error.stage,
            exit_code=error.exit_code,
        )
        raise ApplicationError(
            str(error),
            type=WIZARD_WORKER_EXECUTION_ERROR_TYPE,
            non_retryable=not error.retryable,
        ) from error
    except CancelledError:
        raise
    except Exception as error:
        status_code = getattr(error, "status_code", None)
        wizard_observability.handoff_failed(
            input.team_id,
            input.run_id,
            error_type=type(error).__name__,
            retryable=True,
            status_code=status_code if isinstance(status_code, int) else None,
        )
        raise

    with wizard_span("wizard.artifacts.persist_diff") as span:
        span.set_attribute("wizard.diff.size_bytes", len(result.diff))
        wizard_facade.create_git_diff_artifact(input.team_id, input.run_id, result.diff)
    if result.pull_request is not None:
        wizard_facade.create_pull_request_artifact(
            CreatePullRequestArtifactInput(
                team_id=input.team_id,
                run_id=input.run_id,
                url=result.pull_request.url,
                number=result.pull_request.number,
                repository=result.pull_request.repository,
                head_branch=result.pull_request.head_branch,
                base_branch=result.pull_request.base_branch,
            )
        )

    if result.result_file is not None:
        with wizard_span("wizard.artifacts.persist_result_file"):
            _create_result_file_artifacts(input, result.result_file, has_pull_request=result.pull_request is not None)

    worker_lifecycle.record_worker_usage(input.team_id, input.run_id, input.sandbox_id)
    transition_cloud_run(input.team_id, input.run_id, WizardRunStatus.COMPLETED)


def _create_result_file_artifacts(
    input: PreparedGitRepositoryWorkspace, result_file: bytes, *, has_pull_request: bool
) -> None:
    """The result file is optional and the run completes without it, so each artifact it fails is logged, not raised."""
    try:
        program_result = parse_program_result(result_file)
    except InvalidProgramResultError as error:
        wizard_observability.artifact_skipped(
            input.team_id, input.run_id, artifact_type=WizardRunArtifactType.NOTEBOOK, reason=str(error)
        )
        return

    wizard_facade.create_notebook_artifact(
        CreateNotebookArtifactInput(
            team_id=input.team_id,
            run_id=input.run_id,
            short_id=program_result.notebook_short_id,
            dashboard_ids=program_result.dashboard_ids,
            insight_ids=program_result.insight_ids,
        )
    )

    try:
        projection = build_spend_projection(input.team_id, program_result, has_pull_request=has_pull_request)
    except UnpriceableSpendError as error:
        wizard_observability.artifact_skipped(
            input.team_id, input.run_id, artifact_type=WizardRunArtifactType.SPEND_PROJECTION, reason=str(error)
        )
        return

    wizard_facade.create_spend_projection_artifact(input.team_id, input.run_id, projection)
