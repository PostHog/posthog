"""Approvals for a tool call that a run's sandbox makes, and the step that asks a person for one.

A run cannot pause while a person decides, so the proxy refuses the held call and asks for an approval. The person's
answer reaches the agent as a new message, and the agent calls the tool again. A grant lets that same call through once.
"""

from typing import Literal

from posthog.event_usage import report_user_action

from .connector_approvals import ConnectorApprovalBinding, consume_connector_call_grant
from .facade.contracts import RunCaller, ToolApprovalOutcome, ToolApprovalRequest
from .facade.tool_approval_hooks import request_tool_approval
from .models import MCPServerInstallation, MCPServerInstallationTool
from .policy import GatewayCaller, PolicyContext, ResolvedPolicy, is_policy_state_allowed, save_tool_approval_state

HeldRunCallOutcome = Literal["granted", "asked", "held"]

# Read by the agent, which cannot wait for the person. It ends its turn, and the person's answer starts the next one.
APPROVAL_REQUESTED_MESSAGE = (
    "Tool '{tool_name}' requires approval before it can be called. The user was asked to approve this call. "
    "Do not call the tool again now. Tell the user that you need their approval, then end your turn. "
    "When they answer, you get a message. If they approved, call the tool again with the same arguments."
)


def _server_name(installation: MCPServerInstallation) -> str:
    if installation.display_name:
        return installation.display_name
    if installation.template and installation.template.name:
        return installation.template.name
    return installation.url


def can_always_allow(resolved: ResolvedPolicy | None, *, caller_owns_installation: bool) -> bool:
    """Whether the caller may approve the tool for good. An approval is stored on the caller's own connection, and a
    team rule or ceiling outranks it."""
    if not caller_owns_installation:
        return False
    return resolved is None or (not resolved.locked and is_policy_state_allowed("approved", resolved.team_state))


def settle_held_run_call(
    run_caller: RunCaller | None,
    installation: MCPServerInstallation,
    tool: MCPServerInstallationTool,
    arguments: object,
    policy_context: PolicyContext | None,
    *,
    caller_owns_installation: bool,
) -> HeldRunCallOutcome | None:
    """For a call that needs approval, let it through on a person's grant, else ask a person. None when no run made it.

    A team rule that requires approval stays held: it cannot be approved from a run.
    """
    if run_caller is None:
        return None
    resolved = policy_context.resolve(tool.tool_name, tool.annotations) if policy_context is not None else None
    if resolved is not None and resolved.locked:
        return "held"
    # The run's task scopes the binding, so a grant cannot be used by another run of the same person.
    binding = ConnectorApprovalBinding(
        team_id=installation.team_id,
        user_id=run_caller.user_id,
        installation_id=str(installation.id),
        server_url=installation.url,
        tool_name=tool.tool_name,
        arguments=arguments if isinstance(arguments, dict) else {},
        scope=f"run:{run_caller.sandbox_task_id}",
    )
    if consume_connector_call_grant(binding):
        return "granted"
    asked = request_tool_approval(
        ToolApprovalRequest(
            team_id=installation.team_id,
            user_id=run_caller.user_id,
            sandbox_task_id=run_caller.sandbox_task_id,
            installation_id=str(installation.id),
            server_name=_server_name(installation),
            tool_name=tool.tool_name,
            arguments=binding.arguments,
            call_fingerprint=binding.fingerprint(),
            can_always_allow=can_always_allow(resolved, caller_owns_installation=caller_owns_installation),
        )
    )
    return "asked" if asked else "held"


def answer_message(request: ToolApprovalRequest, outcome: ToolApprovalOutcome) -> str:
    """The person's reply to the agent. It names the tool, because the agent may have done other work since it asked."""
    tool = f"`{request.tool_name}` on {request.server_name}"
    if outcome == "deny":
        return f"I denied the call to {tool}. Do not call it again. Continue without it."
    if outcome == "always_allow":
        return f"I approved {tool} for all calls. Call it again now with the same arguments."
    return f"I approved the call to {tool} once. Call it again now with the same arguments."


def always_allow_run_tool(request: ToolApprovalRequest) -> bool:
    """Approve the tool on the person's own connection, so that later calls need no approval.

    Checks again what the request promised, because a team rule or ceiling can change while the person decides.
    False when the tool stays held.
    """
    if not request.can_always_allow:
        return False
    installation = (
        MCPServerInstallation.objects.filter(
            id=request.installation_id, team_id=request.team_id, user_id=request.user_id
        )
        .select_related("gateway_server", "team", "user")
        .first()
    )
    if installation is None:
        return False
    tool = installation.tools.filter(tool_name=request.tool_name, removed_at__isnull=True).first()
    if tool is None:
        return False
    resolved = (
        PolicyContext(
            team_id=installation.team_id,
            caller=GatewayCaller(kind="member", user_id=request.user_id),
            gateway_server=installation.gateway_server,
            installation=installation,
        ).resolve(tool.tool_name, tool.annotations)
        if installation.gateway_server is not None
        else None
    )
    if not can_always_allow(resolved, caller_owns_installation=True):
        return False
    if save_tool_approval_state(installation, tool, "approved"):
        report_user_action(
            installation.user,
            "mcp_store tool approval changed",
            properties={
                "server_name": request.server_name,
                "server_url": installation.url,
                "tool_name": tool.tool_name,
                "approval_state": "approved",
            },
            team=installation.team,
        )
    return True
