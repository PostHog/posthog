"""Tell a person who can reconnect Slack that a mention went unanswered because of missing scopes.

The person who mentioned PostHog gets their own notice from the webhook. This module covers the
second reader: someone who can fix the install, sent one direct message with a link to the
conversation so they can follow up with the person who asked.
"""

from django.conf import settings
from django.core.cache import cache
from django.db.models import Q
from django.db.utils import DatabaseError

import structlog

from posthog.models.integration import SlackIntegration

from products.slack_app.backend.models import SlackUserProfileCache
from products.slack_app.backend.services.slack_messages import thread_permalink
from products.slack_app.backend.services.slack_user_info import lookup_slack_user_id_by_email

logger = structlog.get_logger(__name__)

# The scopes stay missing until someone reconnects, so the admin gets one reminder per install
# in this interval instead of one per unanswered mention.
MISSING_SCOPES_ADMIN_NOTICE_INTERVAL_SECONDS = 24 * 60 * 60


def missing_scopes_admin_notice_key(integration_id: int) -> str:
    return f"slack_app_missing_scopes_admin_notice:{integration_id}"


def missing_scopes_admin_slack_user_id(slack: SlackIntegration) -> str | None:
    """The Slack user to tell, or None when nobody can be found.

    The PostHog user who connected Slack can reconnect it, so they come first. A Slack
    workspace owner or admin is the fallback, because they can find the right person.
    """
    integration = slack.integration
    creator = integration.created_by
    if creator is not None and creator.is_active and creator.email:
        slack_user_id = lookup_slack_user_id_by_email(slack, integration, creator.email)
        if slack_user_id:
            return slack_user_id
    try:
        return (
            SlackUserProfileCache.objects.filter(Q(is_owner=True) | Q(is_admin=True), integration_id=integration.id)
            .filter(is_bot=False)
            .order_by("-is_owner", "created_at")
            .values_list("slack_user_id", flat=True)
            .first()
        )
    except DatabaseError:
        logger.warning("slack_app_missing_scopes_admin_lookup_failed", integration_id=integration.id)
        return None


def notify_admin_of_missing_scopes(
    slack: SlackIntegration,
    *,
    channel: str,
    message_ts: str,
    slack_user_id: str,
    missing: list[str],
) -> bool:
    """Send the admin a direct message about an unanswered mention. Returns whether it was sent.

    A failed post releases the interval, so the next unanswered mention tries again. No admin to
    tell keeps it, so the lookup runs once per interval instead of on every mention.
    An admin who is the person that mentioned PostHog already has the notice, so they get no second one.
    """
    integration = slack.integration
    admin_slack_user_id = missing_scopes_admin_slack_user_id(slack)
    if admin_slack_user_id is None:
        logger.warning("slack_app_missing_scopes_admin_not_found", integration_id=integration.id)
        return False
    if admin_slack_user_id == slack_user_id:
        return False

    who = f"<@{slack_user_id}>" if slack_user_id else "Someone"
    where = f" in <#{channel}>" if channel else ""
    permalink = thread_permalink(slack, channel, message_ts) if channel and message_ts else None
    lines = [
        f":warning: {who} mentioned PostHog{where}, but PostHog couldn't answer because the Slack "
        f"integration is missing required permissions: `{', '.join(sorted(missing))}`.",
        f"Reconnect Slack from project settings to fix it: {settings.SITE_URL}/integrations/slack",
    ]
    if permalink:
        lines.append(f"Conversation: {permalink}")

    try:
        slack.client.chat_postMessage(channel=admin_slack_user_id, text="\n".join(lines))
    except Exception:
        logger.warning("slack_app_missing_scopes_admin_notice_failed", integration_id=integration.id)
        cache.delete(missing_scopes_admin_notice_key(integration.id))
        return False
    logger.info("slack_app_missing_scopes_admin_notified", integration_id=integration.id)
    return True
