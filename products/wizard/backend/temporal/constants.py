from uuid import UUID

EXECUTE_WIZARD_RUN_WORKFLOW = "execute-wizard-run"
PROJECT_PICKED_SIGNAL = "project_picked"
PROJECT_SELECTION_PATCH = "wizard-project-selection"


def wizard_run_workflow_id(run_id: UUID) -> str:
    return f"wizard-run-{run_id}"
