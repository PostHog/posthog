"""Asks the person behind a Slack task to approve a tool call that the agent cannot make without them.

Each kind of tool registers how it carries out an answer. The MCP Store is one kind (see ``mcp_tool_approval``).
The person gets a private request in the task's thread. Their answer goes to the agent as their reply, so a run that
cannot wait for a person continues when they answer.
"""

import json
import secrets
from collections.abc import Callable
from dataclasses import asdict, field
from typing import Any, Literal

from django.core.cache import cache

import structlog
from slack_sdk.errors import SlackApiError

from posthog.dataclasses import frozen
from posthog.models.integration import SlackIntegration
from posthog.models.user import User
from posthog.slack.channels import MAX_SECTION_CHARS, clip_text
from posthog.slack.formatting import escape_slack_mrkdwn

from products.slack_app.backend.analytics import capture_slack_event
from products.slack_app.backend.feature_flags import is_slack_app_tool_approval_enabled
from products.slack_app.backend.logic.onboarding.step import read_action_value
from products.slack_app.backend.models import SlackThreadTaskMapping
from products.slack_app.backend.services.slack_messages import (
    SLACK_WEBHOOK_TIMEOUT_SECONDS,
    context_block,
    post_slack_ephemeral,
    section_block,
)
from products.slack_app.backend.services.slack_user_info import lookup_slack_user_id_by_email
from products.slack_app.backend.services.workspace_integrations import WorkspaceIntegration, get_integration

logger = structlog.get_logger(__name__)

ACTION_ID_PREFIX = "slack_app_tool_approval:"
ALLOW_ONCE_ACTION_ID = f"{ACTION_ID_PREFIX}allow_once"
ALWAYS_ALLOW_ACTION_ID = f"{ACTION_ID_PREFIX}always_allow"
DENY_ACTION_ID = f"{ACTION_ID_PREFIX}deny"
# pinned: analytics event name, renaming breaks dashboards
REQUESTED_EVENT = "slack app tool approval requested"
# pinned: analytics event name, renaming breaks dashboards
RESOLVED_EVENT = "slack app tool approval resolved"
EXPIRED_TEXT = "This request expired. Ask the agent again if you still need the tool."
NOT_YOURS_TEXT = "Only the person who started this task can answer this request."
# Long enough for a person to come back to the thread. A kind's grant starts at the click, so it needs no margin here.
_PENDING_TTL_SECONDS = 30 * 60
# Covers an agent that calls the tool again in the same turn. Kept short, because Slack drops an ephemeral message on a
# reload or another device, and the person then needs the agent to ask again.
_ASKED_TTL_SECONDS = 2 * 60
# An agent that changes the arguments on every call makes a new request each time. This caps the open requests of a task.
_MAX_REQUESTS_PER_TASK = 5
_TASK_REQUESTS_TTL_SECONDS = 15 * 60
# Half of a section, so that the request stays short enough to read.
_ARGUMENTS_PREVIEW_CHARS = MAX_SECTION_CHARS // 2

ToolApprovalChoice = Literal["allow_once", "always_allow", "deny"]

_CHOICES: dict[str, ToolApprovalChoice] = {
    ALLOW_ONCE_ACTION_ID: "allow_once",
    ALWAYS_ALLOW_ACTION_ID: "always_allow",
    DENY_ACTION_ID: "deny",
}


@frozen
class ToolApprovalPrompt:
    """One tool call to approve, in the terms the person reads. ``kind`` names the handler that carries out the answer."""

    kind: str
    team_id: int
    # The person whose credentials the call uses. Only this person may answer.
    user_id: int
    task_id: str
    tool_name: str
    # Where the tool comes from, for example the MCP server's name.
    source_name: str
    arguments: dict[str, Any] = field(repr=False)
    # Identifies this exact call, so that the person gets one request for it.
    call_key: str
    can_always_allow: bool
    # What else the kind needs to carry out the answer. JSON values only, because it waits in the cache.
    details: dict[str, Any] = field(repr=False)


@frozen
class ToolApprovalKind:
    """How one kind of tool carries out an answer.

    ``apply`` returns what the answer did, because "Always allow" can fall back to allowing once.
    ``agent_message`` is the person's reply to the agent.
    """

    apply: Callable[[ToolApprovalPrompt, ToolApprovalChoice], ToolApprovalChoice]
    agent_message: Callable[[ToolApprovalPrompt, ToolApprovalChoice], str]


_kinds: dict[str, ToolApprovalKind] = {}


def register_tool_approval_kind(name: str, kind: ToolApprovalKind) -> None:
    _kinds[name] = kind


@frozen
class PendingToolApproval:
    prompt: ToolApprovalPrompt
    integration_id: int
    slack_team_id: str
    channel: str
    thread_ts: str
    slack_user_id: str

    @classmethod
    def from_cache(cls, value: object) -> "PendingToolApproval | None":
        if not isinstance(value, dict) or not isinstance(value.get("prompt"), dict):
            return None
        try:
            return cls(**{**value, "prompt": ToolApprovalPrompt(**value["prompt"])})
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
    return f"slack_app:tool_approval:pending:{request_id}"


def _asked_key(prompt: ToolApprovalPrompt) -> str:
    return f"slack_app:tool_approval:asked:{prompt.team_id}:{prompt.kind}:{prompt.call_key}"


def request_tool_approval(prompt: ToolApprovalPrompt) -> bool:
    """Send the person a private approval request in the task's thread. Returns whether they have one to answer.

    The request runs inside the call the agent waits on, so the cheap repeat check comes first and Slack gets a short
    timeout.
    """
    if prompt.kind not in _kinds:
        return False
    asked_key = _asked_key(prompt)
    if not cache.add(asked_key, True, timeout=_ASKED_TTL_SECONDS):
        return True
    request_id = secrets.token_urlsafe(16)
    posted = False
    try:
        posted = _under_task_limit(prompt) and _post_request(prompt, request_id)
    finally:
        # A timeout or a database error must not leave the agent told that the person has a request to answer.
        if not posted:
            cache.delete_many([asked_key, _pending_key(request_id)])
    return posted


def _under_task_limit(prompt: ToolApprovalPrompt) -> bool:
    key = f"slack_app:tool_approval:task_requests:{prompt.team_id}:{prompt.task_id}"
    count = 1 if cache.add(key, 1, _TASK_REQUESTS_TTL_SECONDS) else cache.incr(key)
    return count <= _MAX_REQUESTS_PER_TASK


def _post_request(prompt: ToolApprovalPrompt, request_id: str) -> bool:
    mapping = (
        SlackThreadTaskMapping.objects.filter(team_id=prompt.team_id, task_id=prompt.task_id)
        .order_by("-updated_at")
        .values("integration_id", "slack_workspace_id", "channel", "thread_ts")
        .first()
    )
    if mapping is None:
        return False
    integration = get_integration(prompt.team_id, mapping["integration_id"])
    user = User.objects.filter(id=prompt.user_id, is_active=True).first()
    if integration is None or user is None or not is_slack_app_tool_approval_enabled(integration, user.distinct_id):
        return False
    slack = SlackIntegration(integration, timeout_seconds=SLACK_WEBHOOK_TIMEOUT_SECONDS)
    slack_user_id = lookup_slack_user_id_by_email(slack, integration, user.email)
    if not slack_user_id:
        return False
    pending = PendingToolApproval(
        prompt=prompt,
        integration_id=integration.id,
        slack_team_id=mapping["slack_workspace_id"],
        channel=mapping["channel"],
        thread_ts=mapping["thread_ts"],
        slack_user_id=slack_user_id,
    )
    cache.set(_pending_key(request_id), asdict(pending), timeout=_PENDING_TTL_SECONDS)
    try:
        post_slack_ephemeral(
            slack.client,
            channel=pending.channel,
            user=slack_user_id,
            thread_ts=pending.thread_ts,
            text=_question(prompt),
            blocks=approval_blocks(pending, request_id),
        )
    except SlackApiError:
        logger.warning("slack_app_tool_approval_post_failed", integration_id=integration.id, exc_info=True)
        return False
    capture_slack_event(
        integration,
        REQUESTED_EVENT,
        slack_user_id=slack_user_id,
        posthog_user=user,
        kind=prompt.kind,
        source_name=prompt.source_name,
        tool_name=prompt.tool_name,
        can_always_allow=prompt.can_always_allow,
    )
    return True


def _tool_label(prompt: ToolApprovalPrompt) -> str:
    return f"`{escape_slack_mrkdwn(prompt.tool_name)}` from {escape_slack_mrkdwn(prompt.source_name)}"


def _question(prompt: ToolApprovalPrompt) -> str:
    return f"The agent wants to use {_tool_label(prompt)}. Do you allow it?"


def _arguments_preview(arguments: dict[str, Any]) -> str:
    text = clip_text(json.dumps(arguments, indent=2, ensure_ascii=False, default=str), _ARGUMENTS_PREVIEW_CHARS)
    return escape_slack_mrkdwn(text).replace("```", "` ` `")


def approval_blocks(pending: PendingToolApproval, request_id: str) -> list[dict[str, Any]]:
    prompt = pending.prompt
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
    if prompt.can_always_allow:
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
    blocks = [section_block(_question(prompt))]
    if prompt.arguments:
        blocks.append(section_block(f"```{_arguments_preview(prompt.arguments)}```"))
    blocks.append(context_block("Only you see this request. The agent continues when you answer."))
    blocks.append({"type": "actions", "elements": buttons})
    return blocks


def load_pending(request_id: str) -> PendingToolApproval | None:
    return PendingToolApproval.from_cache(cache.get(_pending_key(request_id)))


def claim_pending(request_id: str) -> bool:
    """Only the first click of a request may act, and a deleted key is the claim."""
    return bool(cache.delete(_pending_key(request_id)))


def release_pending(request_id: str, pending: PendingToolApproval) -> None:
    """Put a claimed request back when its answer failed, so that the buttons on screen still work."""
    cache.set(_pending_key(request_id), asdict(pending), timeout=_PENDING_TTL_SECONDS)


def apply_choice(pending: PendingToolApproval, choice: ToolApprovalChoice) -> ToolApprovalChoice | None:
    """Carry out the person's answer through its kind, and return what it did. None when no kind handles it."""
    kind = _kinds.get(pending.prompt.kind)
    if kind is None:
        return None
    cache.delete(_asked_key(pending.prompt))
    return kind.apply(pending.prompt, choice)


def agent_message(pending: PendingToolApproval, applied: ToolApprovalChoice) -> str:
    return _kinds[pending.prompt.kind].agent_message(pending.prompt, applied)


_OUTCOME_PHRASES: dict[ToolApprovalChoice, str] = {
    "deny": "denied {label}",
    "always_allow": "allowed {label} for all calls",
    "allow_once": "allowed {label} once",
}


def answered_text(pending: PendingToolApproval, requested: ToolApprovalChoice, applied: ToolApprovalChoice) -> str:
    label = _tool_label(pending.prompt)
    if applied == "deny":
        return f"You denied {label}. The agent continues without it."
    if requested == "always_allow" and applied == "allow_once":
        return (
            f"A team setting stops you from allowing {label} for all calls, so you allowed it once. "
            "The agent uses it now."
        )
    return f"You {_OUTCOME_PHRASES[applied].format(label=label)}. The agent uses it now."


def thread_note(pending: PendingToolApproval, applied: ToolApprovalChoice) -> str:
    return f"<@{pending.slack_user_id}> {_OUTCOME_PHRASES[applied].format(label=_tool_label(pending.prompt))}."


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
        kind=pending.prompt.kind,
        source_name=pending.prompt.source_name,
        tool_name=pending.prompt.tool_name,
        requested=requested,
        outcome=applied,
    )
