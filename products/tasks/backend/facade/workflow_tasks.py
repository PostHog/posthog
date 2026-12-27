"""Facade for tasks created by a workflow's "Create AI task" action.

The workflows product resolves which workflow is calling and who owns it, then creates
and starts the task through this boundary.
"""

from products.tasks.backend.facade.contracts import WorkflowTaskRateLimits, WorkflowTaskSlackContext
from products.tasks.backend.logic.services.workflow_task_output import (
    OUTPUT_FIELD_TYPES,
    WorkflowTaskOutputFieldsInvalid,
    build_output_schema,
)
from products.tasks.backend.logic.services.workflow_task_skills import (
    MAX_ATTACHED_SKILLS,
    WorkflowTaskSkillsInvalid,
    validate_skill_names,
)
from products.tasks.backend.logic.services.workflow_tasks import (
    MAX_SELF_SERVE_WORKFLOW_TASK_RATE_CAP_PER_DAY,
    MAX_SELF_SERVE_WORKFLOW_TASK_TEAM_RATE_CAP_PER_DAY,
    WORKFLOW_TASK_RATE_CAP_PER_DAY,
    WORKFLOW_TASK_TEAM_RATE_CAP_PER_DAY,
    WorkflowTaskAICreditsExhausted,
    WorkflowTaskConnectorsInvalid,
    WorkflowTaskLimitExceeded,
    WorkflowTaskOriginKeyConflict,
    WorkflowTaskOwnerIneligible,
    WorkflowTaskRateCapped,
    WorkflowTaskSandboxEnvironmentInvalid,
    WorkflowTaskTeamRateCapped,
    WorkflowTaskUsageLimited,
    create_workflow_task,
    resolve_connectors,
    validate_sandbox_environment,
)

__all__ = [
    "MAX_ATTACHED_SKILLS",
    "MAX_SELF_SERVE_WORKFLOW_TASK_RATE_CAP_PER_DAY",
    "MAX_SELF_SERVE_WORKFLOW_TASK_TEAM_RATE_CAP_PER_DAY",
    "OUTPUT_FIELD_TYPES",
    "WORKFLOW_TASK_RATE_CAP_PER_DAY",
    "WORKFLOW_TASK_TEAM_RATE_CAP_PER_DAY",
    "WorkflowTaskAICreditsExhausted",
    "WorkflowTaskConnectorsInvalid",
    "WorkflowTaskLimitExceeded",
    "WorkflowTaskOriginKeyConflict",
    "WorkflowTaskOutputFieldsInvalid",
    "WorkflowTaskOwnerIneligible",
    "WorkflowTaskRateCapped",
    "WorkflowTaskRateLimits",
    "WorkflowTaskSandboxEnvironmentInvalid",
    "WorkflowTaskSkillsInvalid",
    "WorkflowTaskSlackContext",
    "WorkflowTaskTeamRateCapped",
    "WorkflowTaskUsageLimited",
    "build_output_schema",
    "create_workflow_task",
    "resolve_connectors",
    "validate_sandbox_environment",
    "validate_skill_names",
]
