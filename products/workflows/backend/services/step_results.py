from uuid import UUID

from pydantic import JsonValue

from products.cdp.backend.facade.workflow_step_results import step_succeeded
from products.workflows.backend.facade.contracts import StepCall
from products.workflows.backend.models import HogFlow, WorkflowStepResult
from products.workflows.backend.services.sandbox_email.conversion import is_sensitive


def enable_step_results(*, team_id: int, workflow_id: UUID) -> None:
    HogFlow.objects.filter(team_id=team_id, id=workflow_id, record_step_results=False).update(record_step_results=True)


def prepare_tool_call(team_id: int, workflow_id: UUID, key: str, server: UUID, tool: str) -> StepCall:
    flow = HogFlow.objects.filter(team_id=team_id, team__parent_team_id__isnull=True, id=workflow_id).first()
    if flow is None:
        return StepCall(payload={"detail": "Workflow not found."}, status=404)
    if any(is_sensitive(action) for action in flow.actions):
        return StepCall(
            payload={"detail": "This workflow protects its message contents and cannot store an MCP response."},
            status=403,
        )

    run, step_visit = key.split(":", 1)
    try:
        invocation_id = UUID(run)
    except ValueError:
        return StepCall(payload={"detail": "Invalid invocation identifier."}, status=400)
    step, _ = step_visit.rsplit(":", 1)
    action = next((a for a in flow.actions if a.get("id") == step), {})
    config = action.get("config", {})
    inputs = config.get("inputs", {})
    if (
        flow.status != "active"
        or config.get("template_id") != "template-posthog-call-mcp-tool"
        or inputs.get("server", {}).get("value") != str(server)
        or inputs.get("tool", {}).get("value") != tool
    ):
        return StepCall(payload={"detail": "The active workflow does not declare this tool on this step."}, status=403)
    receipt, created = WorkflowStepResult.objects.get_or_create(
        workflow=flow, dispatch_key=key, defaults={"invocation_id": invocation_id, "step": step}
    )
    if not created:
        if receipt.status == "running":
            return StepCall(payload={"detail": "This call was already dispatched. Its outcome is pending."}, status=409)
        return replay(receipt)
    return StepCall(payload={}, receipt_id=receipt.pk)


def finish_tool_call(
    team_id: int, workflow_id: UUID, receipt_id: int, failed: bool, output: dict[str, JsonValue]
) -> StepCall:
    receipt = WorkflowStepResult.objects.get(pk=receipt_id, workflow_id=workflow_id, workflow__team_id=team_id)
    receipt.status = "failed" if failed else "succeeded"
    receipt.result = output
    receipt.save(update_fields=["status", "result"])
    return replay(receipt)


def replay(receipt: WorkflowStepResult) -> StepCall:
    if receipt.status != "succeeded":
        return StepCall(payload=receipt.result, status=422)
    step_succeeded.send(
        sender=WorkflowStepResult,
        team_id=receipt.workflow.team_id,
        workflow_id=receipt.workflow_id,
        dispatch_key=receipt.dispatch_key,
        value=receipt.result,
    )
    return StepCall(payload={"result_id": str(receipt.pk), "tool_result": receipt.result})


def publish_output(team_id: int, workflow_id: UUID, key: str, value: JsonValue) -> bool:
    if not HogFlow.objects.filter(pk=workflow_id, team_id=team_id, record_step_results=True).exists():
        return False
    step_succeeded.send(
        sender=WorkflowStepResult,
        team_id=team_id,
        workflow_id=workflow_id,
        dispatch_key=key,
        value=value if value is not None else {"status": "succeeded", "output": None},
    )
    return True
