"""Asks the person behind a Slack task to approve a tool call that the MCP Store holds for approval.

The agent cannot wait for the answer. The MCP Store refuses the held call, and tells the agent to end its turn. The
person gets a private request in the task's thread. Their answer goes to the agent as their reply, and an approval
lets the agent's next identical call through.
"""

import json
import secrets
from dataclasses import asdict
from typing import Any, Literal

from django.core.cache import cache

import structlog
from slack_sdk.errors import SlackApiError

from posthog.dataclasses import frozen
from posthog.models.integration import SlackIntegration
from posthog.models.user import User
from posthog.slack.formatting import escape_slack_mrkdwn

from products.mcp_store.backend.facade.api import always_allow_tool, grant_tool_call_once
from products.mcp_store.backend.facade.contracts import ToolApprovalRequest
from products.mcp_store.backend.facade.tool_approval_hooks import register_tool_approval_requester
from products.slack_app.backend.analytics import capture_slack_event
from products.slack_app.backend.feature_flags import is_slack_app_mcp_tool_approval_enabled
from products.slack_app.backend.logic.onboarding.step import read_action_value
from products.slack_app.backend.models import SlackThreadTaskMapping
from products.slack_app.backend.services.slack_messages import context_block, section_block
from products.slack_app.backend.services.slack_user_info import lookup_slack_user_id_by_email
from products.slack_app.backend.services.workspace_integrations import WorkspaceIntegration, get_integration

logger = structlog.get_logger(__name__)

ACTION_ID_PREFIX = "slack_app_mcp_tool_approval:"
ALLOW_ONCE_ACTION_ID = f"{ACTION_ID_PREFIX}allow_once"
ALWAYS_ALLOW_ACTION_ID = f"{ACTION_ID_PREFIX}always_allow"
DENY_ACTION_ID = f"{ACTION_ID_PREFIX}deny"
# pinned: analytics event name, renaming breaks dashboards
REQUESTED_EVENT = "slack app mcp tool approval requested"
# pinned: analytics event name, renaming breaks dashboards
RESOLVED_EVENT = "slack app mcp tool approval resolved"
EXPIRED_TEXT = "This request expired. Ask the agent again if you still need the tool."
NOT_YOURS_TEXT = "Only the person who started this task can answer this request."
# The MCP Store keeps a grant for as long, so an answer that arrives late still lets the call through.
_PENDING_TTL_SECONDS = 30 * 60
# An agent that ignores the instruction to wait calls the tool again. The person gets one request for each call.
_ASKED_TTL_SECONDS = 15 * 60
# Section text holds at most 3000 characters, and the request must stay short enough to read.
_ARGUMENTS_PREVIEW_CHARS = 1500

ToolApprovalChoice = Literal["allow_once", "always_allow", "deny"]

_CHOICES: dict[str, ToolApprovalChoice] = {
    ALLOW_ONCE_ACTION_ID: "allow_once",
    ALWAYS_ALLOW_ACTION_ID: "always_allow",
    DENY_ACTION_ID: "deny",
}


@frozen
class PendingToolApproval:
    request: ToolApprovalRequest
    integration_id: int
    slack_team_id: str
    channel: str
    thread_ts: str
    slack_user_id: str

    def to_cache(self) -> dict[str, Any]:
        return {**asdict(self), "request": asdict(self.request)}

    @classmethod
    def from_cache(cls, value: object) -> "PendingToolApproval | None":
        if not isinstance(value, dict) or not isinstance(value.get("request"), dict):
            return None
        try:
            return cls(**{**value, "request": ToolApprovalRequest(**value["request"])})
        except TypeError:
            return None


@frozen
class ToolApprovalClick:
    choice: ToolApprovalChoice
    integration_id: int
    request_id: str


def is_tool_approval_action(action_id: object) -> bool:
    return isinstance(action_id, str) and action_id in _CHOICES


def read_click(payload: dict[str, Any]) -> ToolApprovalClick | None:
    for action in payload.get("actions") or []:
        choice = _CHOICES.get(action.get("action_id"))
        value = read_action_value(action) if choice else None
        if choice is None or value is None:
            continue
        integration_id = value.get("integration_id")
        request_id = value.get("request_id")
        if isinstance(integration_id, int) and isinstance(request_id, str) and request_id:
            return ToolApprovalClick(choice=choice, integration_id=integration_id, request_id=request_id)
    return None


def integration_hint(payload: dict[str, Any]) -> int | None:
    """The integration a click names, which decides the region that handles it."""
    click = read_click(payload)
    return click.integration_id if click else None


def _pending_key(request_id: str) -> str:
    return f"slack_app:mcp_tool_approval:pending:{request_id}"


def _asked_key(request: ToolApprovalRequest) -> str:
    return f"slack_app:mcp_tool_approval:asked:{request.team_id}:{request.call_fingerprint}"


def request_tool_approval(request: ToolApprovalRequest) -> bool:
    """Send the person a private approval request in the task's thread. Returns whether they have one to answer."""
    mapping = (
        SlackThreadTaskMapping.objects.filter(team_id=request.team_id, task_id=request.sandbox_task_id)
        .order_by("-updated_at")
        .values("integration_id", "slack_workspace_id", "channel", "thread_ts")
        .first()
    )
    if mapping is None:
        return False
    integration = get_integration(request.team_id, mapping["integration_id"])
    user = User.objects.filter(id=request.user_id, is_active=True).only("distinct_id", "email").first()
    if integration is None or user is None or not is_slack_app_mcp_tool_approval_enabled(integration, user.distinct_id):
        return False
    slack = SlackIntegration(integration)
    slack_user_id = lookup_slack_user_id_by_email(slack, integration, user.email)
    if not slack_user_id:
        return False
    asked_key = _asked_key(request)
    if not cache.add(asked_key, True, timeout=_ASKED_TTL_SECONDS):
        return True

    request_id = secrets.token_urlsafe(16)
    pending = PendingToolApproval(
        request=request,
        integration_id=integration.id,
        slack_team_id=mapping["slack_workspace_id"],
        channel=mapping["channel"],
        thread_ts=mapping["thread_ts"],
        slack_user_id=slack_user_id,
    )
    cache.set(_pending_key(request_id), pending.to_cache(), timeout=_PENDING_TTL_SECONDS)
    try:
        slack.client.chat_postEphemeral(
            channel=pending.channel,
            user=slack_user_id,
            thread_ts=pending.thread_ts,
            text=_question(request),
            blocks=approval_blocks(pending, request_id),
        )
    except SlackApiError:
        logger.warning("slack_app_mcp_tool_approval_post_failed", integration_id=integration.id, exc_info=True)
        cache.delete_many([asked_key, _pending_key(request_id)])
        return False
    capture_slack_event(
        integration,
        REQUESTED_EVENT,
        slack_user_id=slack_user_id,
        posthog_user=user,
        server_name=request.server_name,
        tool_name=request.tool_name,
        can_always_allow=request.can_always_allow,
    )
    return True


def _tool_label(request: ToolApprovalRequest) -> str:
    return f"`{escape_slack_mrkdwn(request.tool_name)}` from {escape_slack_mrkdwn(request.server_name)}"


def _question(request: ToolApprovalRequest) -> str:
    return f"The agent wants to use {_tool_label(request)}. Do you allow it?"


def _arguments_preview(arguments: dict[str, Any]) -> str:
    text = json.dumps(arguments, indent=2, ensure_ascii=False, default=str)
    if len(text) > _ARGUMENTS_PREVIEW_CHARS:
        text = text[:_ARGUMENTS_PREVIEW_CHARS] + "\n…"
    return escape_slack_mrkdwn(text).replace("```", "` ` `")


def approval_blocks(pending: PendingToolApproval, request_id: str) -> list[dict[str, Any]]:
    request = pending.request
    value = json.dumps({"integration_id": pending.integration_id, "request_id": request_id})
    buttons: list[dict[str, Any]] = [
        {
            "type": "button",
            "action_id": ALLOW_ONCE_ACTION_ID,
            "text": {"type": "plain_text", "text": "Allow once"},
            "style": "primary",
            "value": value,
        }
    ]
    if request.can_always_allow:
        buttons.append(
            {
                "type": "button",
                "action_id": ALWAYS_ALLOW_ACTION_ID,
                "text": {"type": "plain_text", "text": "Always allow"},
                "value": value,
            }
        )
    buttons.append(
        {"type": "button", "action_id": DENY_ACTION_ID, "text": {"type": "plain_text", "text": "Deny"}, "value": value}
    )
    blocks = [section_block(_question(request))]
    if request.arguments:
        blocks.append(section_block(f"```{_arguments_preview(request.arguments)}```"))
    blocks.append(context_block("Only you see this request. The agent continues when you answer."))
    blocks.append({"type": "actions", "elements": buttons})
    return blocks


def load_pending(request_id: str) -> PendingToolApproval | None:
    return PendingToolApproval.from_cache(cache.get(_pending_key(request_id)))


def claim_pending(request_id: str) -> bool:
    """Only the first click of a request may act, and a deleted key is the claim."""
    return bool(cache.delete(_pending_key(request_id)))


def apply_choice(pending: PendingToolApproval, choice: ToolApprovalChoice) -> ToolApprovalChoice:
    """Carry out the person's answer, and return what it did.

    A team rule or ceiling can change while the person decides. Then "Always allow" grants the call once.
    """
    cache.delete(_asked_key(pending.request))
    if choice == "deny":
        return "deny"
    if choice == "always_allow" and always_allow_tool(pending.request):
        return "always_allow"
    grant_tool_call_once(pending.request)
    return "allow_once"


def answered_text(pending: PendingToolApproval, requested: ToolApprovalChoice, applied: ToolApprovalChoice) -> str:
    label = _tool_label(pending.request)
    if applied == "deny":
        return f"You denied {label}. The agent continues without it."
    if applied == "always_allow":
        return f"You allowed {label} for all calls. The agent uses it now."
    if requested == "always_allow":
        return f"A team setting stops you from allowing {label} for all calls, so you allowed it once. The agent uses it now."
    return f"You allowed {label} once. The agent uses it now."


def thread_note(pending: PendingToolApproval, applied: ToolApprovalChoice) -> str:
    label = _tool_label(pending.request)
    who = f"<@{pending.slack_user_id}>"
    if applied == "deny":
        return f"{who} denied {label}."
    if applied == "always_allow":
        return f"{who} allowed {label} for all calls."
    return f"{who} allowed {label} once."


def agent_message(pending: PendingToolApproval, applied: ToolApprovalChoice) -> str:
    """The person's reply to the agent. It names the tool, because the agent may have done other work since."""
    request = pending.request
    tool = f"`{request.tool_name}` on {request.server_name}"
    if applied == "deny":
        return f"I denied the call to {tool}. Do not call it again. Continue without it."
    if applied == "always_allow":
        return f"I approved {tool} for all calls. Call it again now with the same arguments."
    return f"I approved the call to {tool} once. Call it again now with the same arguments."


def capture_resolved(
    integration: WorkspaceIntegration,
    pending: PendingToolApproval,
    *,
    posthog_user: User,
    requested: ToolApprovalChoice,
    applied: ToolApprovalChoice,
) -> None:
    capture_slack_event(
        integration,
        RESOLVED_EVENT,
        slack_user_id=pending.slack_user_id,
        posthog_user=posthog_user,
        server_name=pending.request.server_name,
        tool_name=pending.request.tool_name,
        requested=requested,
        outcome=applied,
    )


def register() -> None:
    register_tool_approval_requester(request_tool_approval)
