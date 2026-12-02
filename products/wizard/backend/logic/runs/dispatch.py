from uuid import UUID

import structlog

from products.wizard.backend.facade.enums import WizardRunEnvironment, WizardRunStatus
from products.wizard.backend.logic.runs import (
    cancellation as cancellation_service,
    store,
)
from products.wizard.backend.logic.runs.errors import WizardRunDispatchError
from products.wizard.backend.logic.workers.config import local_wizard_source_root
from products.wizard.backend.observability.contracts import WizardRunDispatchOutcome
from products.wizard.backend.observability.service import wizard_observability
from products.wizard.backend.observability.tracing import annotate_run_span, wizard_span
from products.wizard.backend.temporal import client as temporal_client
from products.wizard.backend.temporal.constants import wizard_run_workflow_id
from products.wizard.backend.temporal.contracts import WizardRunActivityInput
from products.wizard.backend.temporal.errors import WizardTemporalError

logger = structlog.get_logger(__name__)


@wizard_span("wizard.run.dispatch")
def dispatch_created_cloud_wizard_run_to_temporal_worker(team_id: int, run_id: UUID) -> None:
    annotate_run_span(team_id, run_id)
    run = store.get_run(team_id, run_id)

    if run.environment != WizardRunEnvironment.CLOUD or run.status != WizardRunStatus.CREATED:
        return

    try:
        temporal_client.start_wizard_run_workflow(
            WizardRunActivityInput(
                team_id=team_id,
                run_id=run_id,
                use_local_wizard_source=local_wizard_source_root() is not None,
            )
        )
    except WizardTemporalError as error:
        # marks the failed dispatch, which returns whether the run has exhausted its retry attempts
        is_exhausted = store.mark_dispatch_failed(team_id, run_id)

        wizard_observability.dispatch_finished(run, WizardRunDispatchOutcome.FAILED)

        raise WizardRunDispatchError(is_exhausted=is_exhausted) from error

    store.mark_dispatch_succeeded(team_id, run_id, wizard_run_workflow_id(run_id))
    if store.cancellation_requested(team_id, run_id):
        cancellation_service.dispatch_cancellation(team_id, run_id)
    wizard_observability.dispatch_finished(run, WizardRunDispatchOutcome.SUCCEEDED)


def signal_project_picked(team_id: int, run_id: UUID) -> None:
    try:
        temporal_client.signal_project_picked(run_id)
    except WizardTemporalError:
        # The workflow reads the pick from the run when its wait ends, so a lost signal only delays it.
        logger.exception("wizard_run_project_picked_signal_failed", team_id=team_id, run_id=str(run_id))
