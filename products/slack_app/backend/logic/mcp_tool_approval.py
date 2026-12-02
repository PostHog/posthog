"""The MCP Store kind of Slack tool approval.

The MCP Store refuses a call that needs approval and tells the agent to end its turn. An approval grants the agent's
next identical call, so the reply asks the agent to call the tool again.
"""

from products.mcp_store.backend.facade.api import always_allow_tool, grant_tool_call_once, tool_approval_answer_message
from products.mcp_store.backend.facade.contracts import ToolApprovalRequest
from products.mcp_store.backend.facade.tool_approval_hooks import register_tool_approval_requester
from products.slack_app.backend.logic.tool_approval import (
    ToolApprovalChoice,
    ToolApprovalKind,
    ToolApprovalPrompt,
    register_tool_approval_kind,
    request_tool_approval,
)

KIND = "mcp"


def _prompt(request: ToolApprovalRequest) -> ToolApprovalPrompt:
    return ToolApprovalPrompt(
        kind=KIND,
        team_id=request.team_id,
        user_id=request.user_id,
        task_id=request.sandbox_task_id,
        tool_name=request.tool_name,
        source_name=request.server_name,
        arguments=request.arguments,
        call_key=request.call_fingerprint,
        can_always_allow=request.can_always_allow,
        details={"installation_id": request.installation_id},
    )


def _request(prompt: ToolApprovalPrompt) -> ToolApprovalRequest:
    return ToolApprovalRequest(
        team_id=prompt.team_id,
        user_id=prompt.user_id,
        sandbox_task_id=prompt.task_id,
        installation_id=prompt.details["installation_id"],
        server_name=prompt.source_name,
        tool_name=prompt.tool_name,
        arguments=prompt.arguments,
        call_fingerprint=prompt.call_key,
        can_always_allow=prompt.can_always_allow,
    )


def request_mcp_tool_approval(request: ToolApprovalRequest) -> bool:
    return request_tool_approval(_prompt(request))


def _apply(prompt: ToolApprovalPrompt, choice: ToolApprovalChoice) -> ToolApprovalChoice:
    """A team rule or ceiling can change while the person decides. Then "Always allow" grants the call once."""
    if choice == "deny":
        return "deny"
    request = _request(prompt)
    if choice == "always_allow" and always_allow_tool(request):
        return "always_allow"
    grant_tool_call_once(request)
    return "allow_once"


def _agent_message(prompt: ToolApprovalPrompt, applied: ToolApprovalChoice) -> str:
    return tool_approval_answer_message(_request(prompt), applied)


def register() -> None:
    register_tool_approval_kind(KIND, ToolApprovalKind(apply=_apply, agent_message=_agent_message))
    register_tool_approval_requester(request_mcp_tool_approval)
