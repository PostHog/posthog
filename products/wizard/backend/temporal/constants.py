from uuid import UUID

EXECUTE_WIZARD_RUN_WORKFLOW = "execute-wizard-run"
APP_PICKED_SIGNAL = "app_picked"
APP_SELECTION_PATCH = "wizard-app-selection"


def wizard_run_workflow_id(run_id: UUID) -> str:
    return f"wizard-run-{run_id}"
