"""Single-use grants for a tool call that a run's sandbox makes, and the step that asks a person for one.

A run cannot pause while a person decides, so the proxy refuses the held call and asks for an approval. The person's
answer reaches the agent as a new message, and the agent calls the tool again. A grant lets that same call through once.
"""

import json
import hashlib
from dataclasses import field
from typing import Any, Literal

from django.core.cache import cache

from posthog.dataclasses import frozen

from .facade.contracts import RunCaller, ToolApprovalRequest
from .facade.tool_approval_hooks import request_tool_approval
from .models import MCPServerInstallation, MCPServerInstallationTool
from .policy import GatewayCaller, PolicyContext, is_policy_state_allowed, mirror_tool_approval_to_gateway

# Longer than a person takes to answer, and the agent calls the tool again as soon as the answer reaches it.
RUN_TOOL_GRANT_TTL_SECONDS = 30 * 60

HeldRunCallOutcome = Literal["granted", "asked", "held"]


@frozen
class RunToolCall:
    caller: RunCaller
    installation_id: str
    tool_name: str
    arguments: dict[str, Any] = field(repr=False)

    def fingerprint(self) -> str:
        payload = json.dumps(
            {
                "team_id": self.caller.team_id,
                "user_id": self.caller.user_id,
                "sandbox_task_id": self.caller.sandbox_task_id,
                "installation_id": self.installation_id,
                "tool_name": self.tool_name,
                "arguments": self.arguments,
            },
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        return hashlib.sha256(payload.encode()).hexdigest()


def _server_name(installation: MCPServerInstallation) -> str:
    if installation.display_name:
        return installation.display_name
    if installation.template and installation.template.name:
        return installation.template.name
    return installation.url


def _grant_key(team_id: int, call_fingerprint: str) -> str:
    return f"mcp:run-tool-grant:{team_id}:{call_fingerprint}"


def grant_run_tool_call(request: ToolApprovalRequest) -> None:
    cache.set(_grant_key(request.team_id, request.call_fingerprint), True, timeout=RUN_TOOL_GRANT_TTL_SECONDS)


def can_always_allow(
    tool: MCPServerInstallationTool, policy_context: PolicyContext | None, *, caller_owns_installation: bool
) -> bool:
    """Whether the caller may approve the tool for good. An approval is stored on the caller's own connection, and a
    team rule or ceiling outranks it."""
    if not caller_owns_installation:
        return False
    if policy_context is None:
        return True
    if policy_context.resolve(tool.tool_name, tool.annotations).locked:
        return False
    return is_policy_state_allowed("approved", policy_context.team_state(tool.tool_name, tool.annotations))


def settle_held_run_call(
    call: RunToolCall,
    installation: MCPServerInstallation,
    tool: MCPServerInstallationTool,
    policy_context: PolicyContext | None,
    *,
    caller_owns_installation: bool,
) -> HeldRunCallOutcome:
    """Let a held call through when a person granted it, else ask a person to approve it.

    A team rule that requires approval stays held: it cannot be approved from a run.
    """
    if policy_context is not None and policy_context.resolve(tool.tool_name, tool.annotations).locked:
        return "held"
    fingerprint = call.fingerprint()
    if cache.delete(_grant_key(call.caller.team_id, fingerprint)):
        return "granted"
    asked = request_tool_approval(
        ToolApprovalRequest(
            team_id=call.caller.team_id,
            user_id=call.caller.user_id,
            sandbox_task_id=call.caller.sandbox_task_id,
            installation_id=call.installation_id,
            server_name=_server_name(installation),
            tool_name=call.tool_name,
            arguments=call.arguments,
            call_fingerprint=fingerprint,
            can_always_allow=can_always_allow(tool, policy_context, caller_owns_installation=caller_owns_installation),
        )
    )
    return "asked" if asked else "held"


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
        .select_related("gateway_server")
        .first()
    )
    if installation is None:
        return False
    tool = installation.tools.filter(tool_name=request.tool_name, removed_at__isnull=True).first()
    if tool is None:
        return False
    policy_context = (
        PolicyContext(
            team_id=installation.team_id,
            caller=GatewayCaller(kind="member", user_id=request.user_id),
            gateway_server=installation.gateway_server,
            installation=installation,
        )
        if installation.gateway_server is not None
        else None
    )
    if not can_always_allow(tool, policy_context, caller_owns_installation=True):
        return False
    if tool.approval_state != "approved":
        tool.approval_state = "approved"
        tool.save(update_fields=["approval_state", "updated_at"])
        mirror_tool_approval_to_gateway(installation, tool.tool_name, "approved")
    return True
