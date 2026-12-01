from temporalio import activity
from temporalio.exceptions import ApplicationError

from posthog.temporal.common.utils import asyncify

from products.wizard.backend.facade import api as wizard_facade
from products.wizard.backend.facade.enums import WizardRunStage, WizardRunStatus
from products.wizard.backend.logic.workers import (
    lifecycle as worker_lifecycle,
    service as cloud_worker,
)
from products.wizard.backend.logic.workers.service import WizardExecutionRequest
from products.wizard.backend.observability.service import wizard_observability
from products.wizard.backend.observability.tracing import annotate_run_span
from products.wizard.backend.temporal.activities.errors import (
    WIZARD_WORKER_EXECUTION_ERROR_TYPE,
    WIZARD_WORKER_TIMEOUT_ERROR_TYPE,
    sanitize_activity_errors,
)
from products.wizard.backend.temporal.activities.lifecycle import transition_cloud_run
from products.wizard.backend.temporal.contracts import PreparedGitRepositoryWorkspace, WizardExecutionActivityResult


@activity.defn(name="wizard_execute")
@asyncify
@sanitize_activity_errors
def execute_wizard(input: PreparedGitRepositoryWorkspace) -> WizardExecutionActivityResult:
    annotate_run_span(input.team_id, input.run_id)
    wizard_facade.update_run_stage(input.team_id, input.run_id, WizardRunStage.EXECUTING_WIZARD)
    run = wizard_facade.get_run(input.team_id, input.run_id)
    try:
        result = cloud_worker.execute_wizard(
            WizardExecutionRequest(
                sandbox_id=input.sandbox_id,
                workspace_path=input.root_path,
                team_id=input.team_id,
                wizard_version=run.program.wizard_version,
                program_command=run.program.command,
                use_local_wizard_source=input.use_local_wizard_source,
                context_mill_version=run.program.context_mill_version,
            )
        )
    except cloud_worker.WizardWorkerTimeoutError as error:
        raise ApplicationError(
            "Wizard Worker timed out.",
            type=WIZARD_WORKER_TIMEOUT_ERROR_TYPE,
            non_retryable=True,
        ) from error
    except cloud_worker.WizardWorkerExecutionError as error:
        # sanitize_activity_errors drops this error's message before Temporal records it, so this log
        # line is the only place the wizard's own failure message survives.
        wizard_observability.wizard_execution_failed(run, error.exit_code, error.wizard_error)
        raise ApplicationError(
            str(error),
            type=error.wizard_error.code if error.wizard_error is not None else WIZARD_WORKER_EXECUTION_ERROR_TYPE,
            non_retryable=True,
        ) from error

    if result.outcome is None:
        return WizardExecutionActivityResult()

    # The run made no change, so there is no diff or pull request to hand off. It completes here.
    worker_lifecycle.record_worker_usage(input.team_id, input.run_id, input.sandbox_id)
    transition_cloud_run(
        input.team_id,
        input.run_id,
        WizardRunStatus.COMPLETED,
        outcome=result.outcome,
        outcome_reason=result.outcome_reason,
    )
    return WizardExecutionActivityResult(run_completed=True)
