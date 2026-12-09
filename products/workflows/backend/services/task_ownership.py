"""Who a workflow's Create AI task steps run as, and who may change or run a workflow that has one."""

from collections.abc import Iterable
from functools import cache
from typing import Any, Final, Literal
from uuid import UUID

import structlog

from posthog.temporal.oauth import resolve_scopes

from products.workflows.backend.facade.contracts import TaskCaller, TaskOwnershipDenied
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow, exit_condition_that_runs
from products.workflows.backend.services.hog_flow_content import DRAFT_CONTENT_FIELDS, without_bytecode_contracts

logger = structlog.get_logger(__name__)

CREATE_TASK_TEMPLATE_ID: Final = "template-posthog-create-task"
TASK_STEP_ACTION_TYPES: Final = frozenset({"function", "function_email", "function_sms", "function_push"})
TASK_WRITE_SCOPE: Final = "task:write"

TaskAccessPreset = Literal["read_only", "full"]
WorkflowActions = list[dict[str, Any]] | dict[str, Any] | None


@cache
def _preset_scopes(preset: TaskAccessPreset) -> tuple[str, ...]:
    return tuple(resolve_scopes(preset, include_internal_scopes=False))


def task_scopes() -> list[str]:
    """Every scope a task step can require, for reading once which of them a caller's key lacks."""
    return list(dict.fromkeys([TASK_WRITE_SCOPE, *_preset_scopes("read_only"), *_preset_scopes("full")]))


def is_task_step(step: Any) -> bool:
    if not isinstance(step, dict) or step.get("type") not in TASK_STEP_ACTION_TYPES:
        return False
    config = step.get("config")
    return isinstance(config, dict) and config.get("template_id") == CREATE_TASK_TEMPLATE_ID


def task_steps(actions: Any) -> list[dict[str, Any]]:
    return [step for step in (actions if isinstance(actions, list) else []) if is_task_step(step)]


def workflow_task_steps(actions: Any, draft: Any) -> list[dict[str, Any]]:
    draft_actions = draft.get("actions") if isinstance(draft, dict) else None
    return [*task_steps(actions), *task_steps(draft_actions)]


def task_step_preset(step: dict[str, Any]) -> TaskAccessPreset:
    inputs = step["config"].get("inputs")
    entry = inputs.get("posthog_mcp_scopes") if isinstance(inputs, dict) else None
    value = entry.get("value") if isinstance(entry, dict) else entry
    return "read_only" if value == "read_only" else "full"


def required_task_scopes(steps: Iterable[dict[str, Any]]) -> list[str]:
    presets = {task_step_preset(step) for step in steps}
    scopes = [TASK_WRITE_SCOPE]
    for preset in ("read_only", "full"):
        if preset in presets:
            scopes.extend(_preset_scopes(preset))
    return list(dict.fromkeys(scopes))


def task_owner_id(flow: HogFlow) -> int | None:
    return flow.task_run_as_user_id if flow.task_run_as_user_id is not None else flow.created_by_id


def task_caller_denial(
    caller: TaskCaller, *, owner_id: int | None, steps: list[dict[str, Any]], require_owner: bool
) -> TaskOwnershipDenied | None:
    if not caller.is_real_user or caller.user_id is None:
        return TaskOwnershipDenied("task_owner_required", None)
    if require_owner and caller.user_id != owner_id:
        return TaskOwnershipDenied("task_owner_required", None)
    missing = [scope for scope in required_task_scopes(steps) if scope in caller.lacking_scopes]
    if missing:
        return TaskOwnershipDenied("task_scope_required", missing[0])
    return None


def check_task_caller(
    caller: TaskCaller,
    *,
    team_id: int,
    hog_flow_id: UUID | str | None,
    owner_id: int | None,
    steps: list[dict[str, Any]],
    require_owner: bool = True,
) -> bool:
    """Raise TaskOwnershipDenied when the caller may not act on these task steps and the check is enforced.
    Unenforced, log the refusal and return False."""
    denial = task_caller_denial(caller, owner_id=owner_id, steps=steps, require_owner=require_owner)
    if denial is None:
        return True
    if caller.enforced():
        raise denial
    logger.warning(
        "workflow_task_owner_gate_shadow_denied",
        team_id=team_id,
        hog_flow_id=str(hog_flow_id) if hog_flow_id is not None else None,
        surface=caller.surface,
        code=denial.code,
        missing_scope=denial.missing_scope,
    )
    return False


def _task_steps_matching(actions: WorkflowActions, step_id: str | None) -> list[dict[str, Any]]:
    return [step for step in task_steps(actions) if step_id is None or step.get("id") == step_id]


def has_task_step(actions: WorkflowActions, *, step_id: str | None = None) -> bool:
    """Whether the actions hold a Create AI task step, or the step `step_id` is one when given."""
    return bool(_task_steps_matching(actions, step_id))


def require_task_caller(
    caller: TaskCaller,
    *,
    team_id: int,
    hog_flow_id: UUID | str | None,
    owner_id: int | None,
    actions: WorkflowActions,
    step_id: str | None = None,
    require_owner: bool = True,
) -> None:
    """Check the caller may run the task steps in `actions`, or only step `step_id` when given."""
    steps = _task_steps_matching(actions, step_id)
    if steps:
        check_task_caller(
            caller,
            team_id=team_id,
            hog_flow_id=hog_flow_id,
            owner_id=owner_id,
            steps=steps,
            require_owner=require_owner,
        )


def _runnable_content(content: dict[str, Any]) -> dict[str, Any]:
    trigger = content.get("trigger")
    trigger_type = trigger.get("type") if isinstance(trigger, dict) else None
    return {**content, "exit_condition": exit_condition_that_runs(trigger_type, content.get("exit_condition"))}


def _executable_content(flow: HogFlow) -> Any:
    draft = flow.draft if isinstance(flow.draft, dict) else None
    return without_bytecode_contracts(
        {
            "live": _runnable_content({field: getattr(flow, field) for field in DRAFT_CONTENT_FIELDS}),
            "draft": _runnable_content({field: draft.get(field) for field in DRAFT_CONTENT_FIELDS}) if draft else None,
            "secrets": [flow.encrypted_inputs or {}, flow.draft_encrypted_inputs or {}],
        }
    )


def settle_task_ownership(before: HogFlow | None, after: HogFlow, caller: TaskCaller | None) -> None:
    """Check a write under the row lock and keep who its task steps run as in step with it.

    `before` is the locked row as it was and `after` the row the write left. A write that leaves no task
    step clears the owner. One that adds the first task step runs them as the caller. Any other change to
    what the workflow runs needs the owner. Raises TaskOwnershipDenied to roll the write back."""
    if caller is None:
        return
    after_steps = workflow_task_steps(after.actions, after.draft)
    if not after_steps:
        _set_task_owner(after, None)
        return
    if before is not None and _executable_content(before) == _executable_content(after):
        return
    before_steps = workflow_task_steps(before.actions, before.draft) if before is not None else []
    if before_steps:
        check_task_caller(
            caller,
            team_id=after.team_id,
            hog_flow_id=after.id,
            owner_id=task_owner_id(before) if before is not None else None,
            steps=after_steps,
        )
        return
    check_task_caller(
        caller, team_id=after.team_id, hog_flow_id=after.id, owner_id=None, steps=after_steps, require_owner=False
    )
    if caller.is_real_user and caller.user_id is not None:
        _set_task_owner(after, caller.user_id)


def _set_task_owner(flow: HogFlow, user_id: int | None) -> None:
    if flow.task_run_as_user_id == user_id:
        return
    HogFlow.objects.filter(pk=flow.pk, team_id=flow.team_id).update(task_run_as_user_id=user_id)
    flow.task_run_as_user_id = user_id
