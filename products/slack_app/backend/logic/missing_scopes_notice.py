"""Tell people that a mention went unanswered because the Slack install is missing scopes.

Two people need to know. The person who mentioned PostHog gets a notice from the webhook, so
they know why nothing answers. Someone who can reconnect Slack gets one direct message with a
link to the conversation, so they can fix the install and follow up with the person who asked.
"""

from django.conf import settings
from django.core.cache import cache
from django.db.models import Q

import structlog

from posthog.models.integration import SlackIntegration
from posthog.models.organization import OrganizationMembership

from products.slack_app.backend.models import SlackUserProfileCache
from products.slack_app.backend.services.slack_messages import (
    SLACK_WEBHOOK_TIMEOUT_SECONDS,
    post_slack_ephemeral,
    post_slack_thread_reply,
    thread_permalink,
)
from products.slack_app.backend.services.slack_user_info import get_slack_user_info, lookup_slack_user_id_by_email

logger = structlog.get_logger(__name__)

# Both notices repeat themselves until someone reconnects Slack, so each person gets one per interval.
MISSING_SCOPES_NOTICE_INTERVAL_SECONDS = 60 * 60
MISSING_SCOPES_NOTICE_THROTTLED = "throttled"
MISSING_SCOPES_ADMIN_NOTICE_INTERVAL_SECONDS = 24 * 60 * 60
# Each candidate costs a `users.info` call, so the fallback stops after a few stale admins.
MISSING_SCOPES_ADMIN_CANDIDATES_CHECKED = 5


def missing_scopes_admin_notice_key(integration_id: int) -> str:
    return f"slack_app_missing_scopes_admin_notice:{integration_id}"


def _event_str(event: dict, key: str) -> str:
    value = event.get(key)
    return value if isinstance(value, str) else ""


def notify_missing_scopes(
    slack: SlackIntegration,
    event: dict,
    missing: frozenset[str],
    *,
    blocked_action: str = "reply",
) -> str | None:
    """Tell the user the install is missing scopes and how to fix it.

    `blocked_action` names what the missing scopes stop PostHog from doing, for a scope
    that disables one feature instead of every reply.

    `chat:write` has been part of the base Slack scope set since the integration existed,
    so the feedback post itself is safe to attempt even when other scopes are absent.

    A user gets the notice at most once per ``MISSING_SCOPES_NOTICE_INTERVAL_SECONDS`` for
    an install, because it says the same thing on every mention until an admin reconnects.
    Returns the surface that took the notice ("thread", "ephemeral" or "dm"),
    ``MISSING_SCOPES_NOTICE_THROTTLED`` when the user already got it in the interval, or
    None when no surface took it, so callers can record what the user was left with.
    """
    channel = _event_str(event, "channel")
    message_ts = _event_str(event, "ts")
    # Slack sets `thread_ts` to `ts` on the root of a thread, which is still a top-level post.
    event_thread_ts = _event_str(event, "thread_ts")
    raw_thread_ts = event_thread_ts if event_thread_ts and event_thread_ts != message_ts else None
    thread_ts = raw_thread_ts or message_ts
    slack_user_id = _event_str(event, "user")
    integration = slack.integration

    logger.warning(
        "slack_app_slack_missing_scopes",
        integration_id=integration.id,
        team_id=integration.team_id,
        missing=sorted(missing),
    )

    throttle_key = f"slack_app_missing_scopes_notice:{integration.id}:{slack_user_id}"
    if slack_user_id and not cache.add(throttle_key, 1, timeout=MISSING_SCOPES_NOTICE_INTERVAL_SECONDS):
        logger.info(
            "slack_app_missing_scopes_notice_throttled",
            integration_id=integration.id,
            slack_user_id=slack_user_id,
        )
        return MISSING_SCOPES_NOTICE_THROTTLED

    surface = _deliver_notice(slack, channel, raw_thread_ts, thread_ts, slack_user_id, missing, blocked_action)
    if surface is None:
        # A notice that reached nobody must not use up the interval, so the next mention tries again.
        cache.delete(throttle_key)
        logger.warning(
            "slack_app_missing_scopes_notice_undelivered",
            integration_id=integration.id,
            team_id=integration.team_id,
            channel=channel,
            slack_user_id=slack_user_id,
            missing=sorted(missing),
        )
    return surface


def queue_missing_scopes_admin_notice(slack: SlackIntegration, event: dict, missing: frozenset[str]) -> bool:
    """Queue a direct message to a person who can reconnect Slack. Returns whether it was queued.

    The lookup, the permalink and the post are three Slack calls, so they run in a task outside
    the webhook. The interval is claimed here so that a burst of mentions queues one task.
    """
    integration = slack.integration
    key = missing_scopes_admin_notice_key(integration.id)
    if not cache.add(key, 1, timeout=MISSING_SCOPES_ADMIN_NOTICE_INTERVAL_SECONDS):
        return False
    # noqa reason: the task module imports this module, so a module-level import here would be circular.
    from products.slack_app.backend.tasks import notify_slack_admin_of_missing_scopes  # noqa: PLC0415

    try:
        notify_slack_admin_of_missing_scopes.delay(
            team_id=integration.team_id,
            integration_id=integration.id,
            channel=_event_str(event, "channel"),
            message_ts=_event_str(event, "ts"),
            slack_user_id=_event_str(event, "user"),
            missing=sorted(missing),
        )
    except Exception:
        cache.delete(key)
        logger.exception("slack_app_missing_scopes_admin_notice_dispatch_failed", integration_id=integration.id)
        return False
    return True


def _deliver_notice(
    slack: SlackIntegration,
    channel: str,
    raw_thread_ts: str | None,
    thread_ts: str,
    slack_user_id: str,
    missing: frozenset[str],
    blocked_action: str,
) -> str | None:
    """Post the notice to the thread, then an ephemeral in the channel, then a direct message.

    A surface can refuse the post for reasons the missing scopes cause, so each one falls
    back to the next. Returns the surface that took the notice, or None.
    """
    integration = slack.integration
    missing_list = ", ".join(sorted(missing))
    settings_url = f"{settings.SITE_URL}/integrations/slack"
    fix = f"A project admin needs to reconnect Slack from project settings: {settings_url}"
    text = (
        f":warning: PostHog can't {blocked_action} because the Slack integration is missing required "
        f"permissions: `{missing_list}`.\n{fix}"
    )

    # The client is held in a local because ``SlackIntegration.client`` builds a new one on
    # every access, and the timeout must apply to the client that makes the request.
    client = slack.client
    client.timeout = SLACK_WEBHOOK_TIMEOUT_SECONDS
    if channel and thread_ts and slack_user_id:
        try:
            if post_slack_thread_reply(client, channel=channel, thread_ts=thread_ts, text=text) is not None:
                return "thread"
        except Exception:
            logger.warning("slack_app_missing_scopes_thread_notice_failed", integration_id=integration.id)
        # The thread reply is skipped when `conversations.history` does not return a mention posted a
        # moment ago. A top-level mention gets a channel-level ephemeral, because Slack shows a
        # threaded ephemeral only to a user who has that thread open.
        try:
            post_slack_ephemeral(client, channel=channel, user=slack_user_id, thread_ts=raw_thread_ts, text=text)
            return "ephemeral"
        except Exception:
            logger.warning("slack_app_missing_scopes_ephemeral_notice_failed", integration_id=integration.id)

    if slack_user_id:
        where = f" to your message in <#{channel}>" if channel else ""
        dm_text = (
            f":warning: PostHog can't {blocked_action}{where} because the Slack integration is missing required "
            f"permissions: `{missing_list}`.\n{fix}"
        )
        try:
            # A user ID as the channel posts to the app's direct message with that user.
            client.chat_postMessage(channel=slack_user_id, text=dm_text)
            return "dm"
        except Exception:
            logger.warning("slack_app_missing_scopes_dm_notice_failed", integration_id=integration.id)
    return None


def missing_scopes_admin_slack_user_id(slack: SlackIntegration) -> str | None:
    """The Slack user to tell, or None when nobody can be found.

    The message names a person, a channel and a conversation, so it goes only to someone who
    holds a privileged role now. The PostHog user who connected Slack comes first while they
    still belong to the organization that owns the install, because they can reconnect it. A
    Slack workspace owner or admin is the fallback, confirmed with Slack before it is used.
    Raises when a failed lookup leaves the answer unknown, so the caller can try again later.
    """
    integration = slack.integration
    lookup_error: Exception | None = None
    try:
        creator_slack_user_id = _creator_slack_user_id(slack)
    except Exception as error:
        # A timeout does not show that the creator is missing from Slack, so it is raised
        # only if no workspace admin can take the message instead.
        logger.warning("slack_app_missing_scopes_creator_lookup_failed", integration_id=integration.id)
        lookup_error = error
    else:
        if creator_slack_user_id:
            return creator_slack_user_id

    candidates = (
        SlackUserProfileCache.objects.filter(Q(is_owner=True) | Q(is_admin=True), integration_id=integration.id)
        .filter(is_bot=False)
        .order_by("-is_owner", "created_at")
        .values_list("slack_user_id", flat=True)[:MISSING_SCOPES_ADMIN_CANDIDATES_CHECKED]
    )
    for candidate in candidates:
        if _is_current_workspace_admin(slack, candidate):
            return candidate
    if lookup_error is not None:
        raise lookup_error
    return None


def _creator_slack_user_id(slack: SlackIntegration) -> str | None:
    integration = slack.integration
    creator = integration.created_by
    if creator is None or not creator.is_active or not creator.email:
        return None
    still_a_member = OrganizationMembership.objects.filter(
        organization_id=integration.team.organization_id, user_id=creator.id
    ).exists()
    if not still_a_member:
        return None
    return lookup_slack_user_id_by_email(slack, integration, creator.email)


def _is_current_workspace_admin(slack: SlackIntegration, slack_user_id: str) -> bool:
    # The cached role flags are only as new as the last lookup, so the role is read again
    # through the same freshness window that every other profile read uses.
    user = get_slack_user_info(slack, slack.integration, slack_user_id).get("user")
    if not isinstance(user, dict) or user.get("deleted") or user.get("is_bot"):
        return False
    return bool(user.get("is_owner") or user.get("is_admin"))


def notify_admin_of_missing_scopes(
    slack: SlackIntegration,
    *,
    channel: str,
    message_ts: str,
    slack_user_id: str,
    missing: list[str],
) -> bool:
    """Send the admin a direct message about an unanswered mention. Returns whether it was sent.

    A failed lookup or post releases the interval, so the next unanswered mention tries again. No
    admin to tell keeps it, so the lookup runs once per interval instead of on every mention.
    An admin who is the person that mentioned PostHog already has the notice, so they get no second one.
    """
    integration = slack.integration
    try:
        admin_slack_user_id = missing_scopes_admin_slack_user_id(slack)
    except Exception:
        logger.warning("slack_app_missing_scopes_admin_lookup_failed", integration_id=integration.id, exc_info=True)
        cache.delete(missing_scopes_admin_notice_key(integration.id))
        return False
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
