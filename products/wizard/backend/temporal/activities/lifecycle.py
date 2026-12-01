from uuid import UUID

from temporalio import activity

from posthog.temporal.common.utils import asyncify

from products.wizard.backend.facade import api as wizard_facade
from products.wizard.backend.facade.contracts import WizardRunDTO
from products.wizard.backend.facade.enums import WizardRunEnvironment, WizardRunOutcome, WizardRunStatus
from products.wizard.backend.facade.errors import IllegalStatusTransitionError
from products.wizard.backend.observability.tracing import annotate_run_span
from products.wizard.backend.temporal.activities.errors import sanitize_activity_errors
from products.wizard.backend.temporal.contracts import WizardRunFinalizationActivityInput


@activity.defn(name="wizard_finalize_run")
@asyncify
@sanitize_activity_errors
def finalize_run(input: WizardRunFinalizationActivityInput) -> None:
    annotate_run_span(input.team_id, input.run_id)
    transition_cloud_run(
        input.team_id,
        input.run_id,
        input.status,
        error_code=input.error_code,
    )


def transition_cloud_run(
    team_id: int,
    run_id: UUID,
    status: WizardRunStatus,
    *,
    error_code: str | None = None,
    outcome: WizardRunOutcome | None = None,
    outcome_reason: str | None = None,
) -> None:
    current = _get_cloud_run(team_id, run_id)

    if _is_settled(current, status, error_code):
        return

    try:
        wizard_facade.update_run_status(
            team_id,
            run_id,
            status,
            error_code=error_code,
            outcome=outcome,
            outcome_reason=outcome_reason,
        )
    except IllegalStatusTransitionError:
        current = _get_cloud_run(team_id, run_id)

        if _is_settled(current, status, error_code):
            return

        raise


def _get_cloud_run(team_id: int, run_id: UUID) -> WizardRunDTO:
    run = wizard_facade.get_run(team_id, run_id)

    if run.environment != WizardRunEnvironment.CLOUD:
        raise ValueError("Wizard Run transitions require a cloud Wizard Run.")

    return run


def _is_settled(
    run: WizardRunDTO,
    status: WizardRunStatus,
    error_code: str | None,
) -> bool:
    """
    Determines if the Wizard Run is already in a settled state for the given status and error code.
    """

    if _matches_status_and_error_code(run, status, error_code):
        return True

    return run.status == WizardRunStatus.CANCELLED and status in (
        WizardRunStatus.FAILED,
        WizardRunStatus.COMPLETED,
    )


def _matches_status_and_error_code(
    run: WizardRunDTO,
    status: WizardRunStatus,
    error_code: str | None,
) -> bool:
    """
    Checks if the Wizard Run's status and error code match the provided values.
    """

    return run.status == status and run.error_code == error_code
