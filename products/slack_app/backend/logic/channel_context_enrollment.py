"""Telling a channel that PostHog keeps notes about it in the organization's context wiki, and letting it say no.

A channel is enrolled the first time its description is stored, which happens when the bot joins it or is
mentioned there. Enrollment posts one notice with a button that anyone in the channel can use to turn the notes
off, and turn them back on.
"""

import json
from typing import Any

from django.utils import timezone

import structlog

from posthog.models.integration import SlackIntegration
from posthog.slack.block_actions import register_block_action_handler

from products.slack_app.backend.analytics import capture_slack_event
from products.slack_app.backend.models import SlackChannel
from products.slack_app.backend.services.channel_metadata import clear_stored_description
from products.slack_app.backend.services.workspace_integrations import WorkspaceIntegration, get_integration

logger = structlog.get_logger(__name__)

ACTION_ID_PREFIX = "slack_app_channel_context_"
TURN_OFF_ACTION_ID = f"{ACTION_ID_PREFIX}turn_off"
TURN_ON_ACTION_ID = f"{ACTION_ID_PREFIX}turn_on"

ENROLLED_TEXT = (
    "PostHog keeps notes about this channel in your organization's context wiki, so agents working on requests "
    "from here know what the channel is about. The notes come from the channel's description and its messages. "
    "Anyone in this channel can turn this off."
)
OPTED_OUT_TEXT = "PostHog no longer keeps notes about this channel, and it deleted the channel description it stored."


def notice_blocks(*, integration: WorkspaceIntegration, opted_out: bool) -> list[dict[str, Any]]:
    # Registered buttons carry the integration id, so the click reaches the region that owns the integration.
    value = json.dumps({"integration_id": integration.id, "team_id": integration.team_id})
    button = (
        {"text": "Turn on", "action_id": TURN_ON_ACTION_ID}
        if opted_out
        else {"text": "Turn off", "action_id": TURN_OFF_ACTION_ID}
    )
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": OPTED_OUT_TEXT if opted_out else ENROLLED_TEXT}},
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": button["text"]},
                    "action_id": button["action_id"],
                    "value": value,
                }
            ],
        },
    ]


def enroll_channel(slack: SlackIntegration, integration: WorkspaceIntegration, slack_channel_id: str) -> bool:
    """Post the notice once for a channel whose description was just stored. Returns whether it posted.

    The claim is one conditional update, so two refreshes racing for the same channel post one notice. A failed
    post gives the claim back, so the next refresh tries again rather than collecting without a notice.
    """
    rows = SlackChannel.objects.filter(
        slack_workspace_id=integration.integration_id or "", slack_channel_id=slack_channel_id
    )
    if not rows.filter(context_enrolled_at__isnull=True, context_opted_out_at__isnull=True).update(
        context_enrolled_at=timezone.now()
    ):
        return False
    try:
        slack.client.chat_postMessage(
            channel=slack_channel_id,
            text=ENROLLED_TEXT,
            blocks=notice_blocks(integration=integration, opted_out=False),
        )
    except Exception:
        logger.warning("slack_app_channel_context_notice_failed", integration_id=integration.id, exc_info=True)
        rows.update(context_enrolled_at=None)
        return False
    capture_slack_event(integration, "slack app channel context enrolled", channel_id=slack_channel_id)
    return True


def handle_notice_click(payload: dict[str, Any], action: dict[str, Any]) -> None:
    # Deferred, because this module is imported from AppConfig.ready() and these load the Celery and HTTP stacks.
    from products.slack_app.backend.services.inbox_interactivity import post_response_url  # noqa: PLC0415
    from products.slack_app.backend.tasks import refresh_slack_channel_metadata  # noqa: PLC0415

    try:
        value = json.loads(action.get("value") or "{}")
    except ValueError:
        return
    slack_workspace_id = (payload.get("team") or {}).get("id")
    slack_channel_id = (payload.get("channel") or {}).get("id")
    integration_id, team_id = value.get("integration_id"), value.get("team_id")
    if not (slack_workspace_id and slack_channel_id and isinstance(integration_id, int) and isinstance(team_id, int)):
        return
    integration = get_integration(team_id, integration_id)
    if integration is None or integration.integration_id != slack_workspace_id:
        return

    turning_off = action.get("action_id") == TURN_OFF_ACTION_ID
    if turning_off:
        SlackChannel.objects.update_or_create(
            slack_workspace_id=slack_workspace_id,
            slack_channel_id=slack_channel_id,
            defaults={"context_opted_out_at": timezone.now()},
        )
        clear_stored_description(slack_workspace_id, slack_channel_id)
    else:
        SlackChannel.objects.filter(slack_workspace_id=slack_workspace_id, slack_channel_id=slack_channel_id).update(
            context_opted_out_at=None
        )
        refresh_slack_channel_metadata.delay(
            team_id=team_id, integration_id=integration_id, slack_channel_id=slack_channel_id
        )
    post_response_url(
        payload.get("response_url") or "",
        {
            "replace_original": True,
            "text": OPTED_OUT_TEXT if turning_off else ENROLLED_TEXT,
            "blocks": notice_blocks(integration=integration, opted_out=turning_off),
        },
    )
    capture_slack_event(
        integration,
        "slack app channel context turned off" if turning_off else "slack app channel context turned on",
        slack_user_id=(payload.get("user") or {}).get("id"),
        channel_id=slack_channel_id,
    )


def connect() -> None:
    register_block_action_handler(ACTION_ID_PREFIX, handle_notice_click)
