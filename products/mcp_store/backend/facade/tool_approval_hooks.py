"""Asks a person to approve a tool call that a run's sandbox made. The products that start runs register a requester,
because the MCP Store cannot import them. Loads on django.setup(), so keep it light."""

from collections.abc import Callable

import structlog

from .contracts import ToolApprovalRequest

logger = structlog.get_logger(__name__)

# Returns True when it asked a person about the call, now or earlier. False when the run is not one it knows.
ToolApprovalRequester = Callable[[ToolApprovalRequest], bool]

_requesters: list[ToolApprovalRequester] = []


def register_tool_approval_requester(requester: ToolApprovalRequester) -> None:
    if requester not in _requesters:
        _requesters.append(requester)


def request_tool_approval(request: ToolApprovalRequest) -> bool:
    """Whether a requester asked a person. A requester that fails counts as not asked, so the call stays held."""
    asked = False
    for requester in _requesters:
        try:
            asked = requester(request) or asked
        except Exception:
            logger.exception(
                "mcp_store_tool_approval_request_failed",
                team_id=request.team_id,
                installation_id=request.installation_id,
                tool_name=request.tool_name,
            )
    return asked
