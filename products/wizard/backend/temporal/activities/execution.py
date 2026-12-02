from collections.abc import Iterator
from contextlib import contextmanager

from temporalio import activity
from temporalio.exceptions import ApplicationError

from posthog.temporal.common.utils import asyncify

from products.wizard.backend.facade import api as wizard_facade
from products.wizard.backend.facade.contracts import WizardRunDTO
from products.wizard.backend.facade.enums import WizardRunStage
from products.wizard.backend.facade.validation import supports_project_discovery_step
from products.wizard.backend.logic.workers import service as cloud_worker
from products.wizard.backend.logic.workers.service import WizardExecutionRequest
from products.wizard.backend.observability.service import wizard_observability
from products.wizard.backend.observability.tracing import annotate_run_span
from products.wizard.backend.temporal.activities.errors import (
    WIZARD_WORKER_EXECUTION_ERROR_TYPE,
    WIZARD_WORKER_TIMEOUT_ERROR_TYPE,
    sanitize_activity_errors,
)
from products.wizard.backend.temporal.contracts import (
    PreparedGitRepositoryWorkspace,
    WizardProjectSelectionStep,
    WizardRunActivityInput,
)


@activity.defn(name="wizard_discover_projects")
@asyncify
@sanitize_activity_errors
def discover_projects(input: PreparedGitRepositoryWorkspace) -> WizardProjectSelectionStep:
    annotate_run_span(input.team_id, input.run_id)
    run = wizard_facade.get_run(input.team_id, input.run_id)
    if not _has_project_discovery_step(input, run):
        return WizardProjectSelectionStep()

    wizard_facade.update_run_stage(input.team_id, input.run_id, WizardRunStage.SELECTING_PROJECT)
    with _worker_failures(run):
        result = cloud_worker.discover_projects(_execution_request(input, run))
    try:
        run = wizard_facade.record_project_discovery_result(input.team_id, input.run_id, result)
    except ValueError as error:
        raise ApplicationError(
            "The Wizard's discovery result could not be read.",
            type=WIZARD_WORKER_EXECUTION_ERROR_TYPE,
            non_retryable=True,
        ) from error
    return _project_step(run)


@activity.defn(name="wizard_settle_project_selection")
@asyncify
@sanitize_activity_errors
def settle_project_selection(input: WizardRunActivityInput) -> WizardProjectSelectionStep:
    annotate_run_span(input.team_id, input.run_id)
    return _project_step(wizard_facade.settle_project_selection(input.team_id, input.run_id))


@activity.defn(name="wizard_execute")
@asyncify
@sanitize_activity_errors
def execute_wizard(input: PreparedGitRepositoryWorkspace) -> None:
    annotate_run_span(input.team_id, input.run_id)
    wizard_facade.update_run_stage(input.team_id, input.run_id, WizardRunStage.EXECUTING_WIZARD)
    run = wizard_facade.get_run(input.team_id, input.run_id)
    with _worker_failures(run):
        cloud_worker.execute_wizard(_execution_request(input, run))


def _has_project_discovery_step(input: PreparedGitRepositoryWorkspace, run: WizardRunDTO) -> bool:
    return input.use_local_wizard_source or supports_project_discovery_step(run.program.wizard_version)


def _execution_request(input: PreparedGitRepositoryWorkspace, run: WizardRunDTO) -> WizardExecutionRequest:
    selection = run.project_selection
    return WizardExecutionRequest(
        sandbox_id=input.sandbox_id,
        workspace_path=input.root_path,
        team_id=input.team_id,
        wizard_version=run.program.wizard_version,
        program_command=run.program.command,
        use_local_wizard_source=input.use_local_wizard_source,
        context_mill_version=run.program.context_mill_version,
        project=selection.selected_project if selection is not None else None,
        reuse_install=_has_project_discovery_step(input, run),
    )


def _project_step(run: WizardRunDTO) -> WizardProjectSelectionStep:
    selection = run.project_selection
    if selection is None:
        return WizardProjectSelectionStep()
    waits = selection.expires_at is not None
    return WizardProjectSelectionStep(waits=waits, nothing_to_set_up=not waits and selection.selected_project is None)


@contextmanager
def _worker_failures(run: WizardRunDTO) -> Iterator[None]:
    try:
        yield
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
