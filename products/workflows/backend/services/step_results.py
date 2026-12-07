from datetime import timedelta
from uuid import UUID

from django.utils import timezone

from pydantic import JsonValue

from posthog.exceptions_capture import capture_exception

from products.cdp.backend.facade.workflow_step_results import step_succeeded
from products.workflows.backend.facade.contracts import StepCall
from products.workflows.backend.models import HogFlow, WorkflowStepResult
from products.workflows.backend.services.sandbox_email.conversion import is_sensitive

ABANDONED_DISPATCH_AFTER = timedelta(minutes=2)


def enable_step_results(*, team_id: int, workflow_id: UUID) -> None:
    flow = HogFlow.objects.filter(team_id=team_id, id=workflow_id, record_step_results=False).first()
    if flow is None:
        return
    flow.record_step_results = True
    flow.save(update_fields=["record_step_results", "updated_at"])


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
    receipt, created = WorkflowStepResult.objects.for_team(team_id).get_or_create(
        workflow=flow, dispatch_key=key, defaults={"team_id": team_id, "invocation_id": invocation_id, "step": step}
    )
    if not created:
        if receipt.status != "running":
            return replay(receipt)
        now = timezone.now()
        reclaimed = (
            WorkflowStepResult.objects.for_team(team_id)
            .filter(pk=receipt.pk, status="running", created_at__lt=now - ABANDONED_DISPATCH_AFTER)
            .update(created_at=now)
        )
        if not reclaimed:
            return StepCall(payload={"detail": "This call was already dispatched. Its outcome is pending."}, status=409)
    return StepCall(payload={}, receipt_id=receipt.pk)


def finish_tool_call(
    team_id: int, workflow_id: UUID, receipt_id: int, failed: bool, output: dict[str, JsonValue]
) -> StepCall:
    receipt = WorkflowStepResult.objects.for_team(team_id).get(
        pk=receipt_id, workflow_id=workflow_id, workflow__team_id=team_id
    )
    receipt.status = "failed" if failed else "succeeded"
    receipt.result = output
    receipt.save(update_fields=["status", "result"])
    return replay(receipt)


def replay(receipt: WorkflowStepResult) -> StepCall:
    if receipt.status != "succeeded":
        return StepCall(payload=receipt.result, status=422)
    announce_step_success(receipt.workflow.team_id, receipt.workflow_id, receipt.dispatch_key, receipt.result)
    return StepCall(payload={"result_id": str(receipt.pk), "tool_result": receipt.result})


def publish_output(team_id: int, workflow_id: UUID, key: str, value: JsonValue) -> bool:
    if not HogFlow.objects.filter(pk=workflow_id, team_id=team_id, record_step_results=True).exists():
        return False
    announce_step_success(
        team_id, workflow_id, key, value if value is not None else {"status": "succeeded", "output": None}
    )
    return True


def announce_step_success(team_id: int, workflow_id: UUID, dispatch_key: str, value: JsonValue) -> None:
    responses = step_succeeded.send_robust(
        sender=WorkflowStepResult,
        team_id=team_id,
        workflow_id=workflow_id,
        dispatch_key=dispatch_key,
        value=value,
    )
    for _, response in responses:
        if isinstance(response, Exception):
            capture_exception(response)
