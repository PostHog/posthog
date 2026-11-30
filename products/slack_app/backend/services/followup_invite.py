"""The line under a PostHog-authored Slack message that invites the reader to ask a follow-up.

What the line says depends on the install: a workspace whose bot can answer a mention is invited to
send one, and a workspace whose bot cannot is offered the setup link instead. Other products reach
these through ``facade.api``.
"""

from typing import Any, Literal

import structlog

from posthog.integrations import IntegrationRecord
from posthog.redis import get_client

from products.slack_app.backend.analytics import capture_slack_event, slack_session_id
from products.slack_app.backend.facade.enums import SlackFollowupInviteSurface
from products.slack_app.backend.feature_flags import is_slack_app_alert_followup_invite_enabled
from products.slack_app.backend.services.slack_scopes import bot_is_ready
from products.slack_app.backend.services.workspace_integrations import WorkspaceIntegration

logger = structlog.get_logger(__name__)

BOT_SETUP_DOCS_URL = "https://posthog.com/docs/slack-app"

FollowupInviteVariant = Literal["mention", "setup"]

_ALERT_INVITE_UTM_TAGS = "utm_source=slack&utm_medium=alert&utm_campaign=alert_followup"
# A first mention is counted as converted when it comes within 28 days of the invite, so the thread
# keeps its surface for that long.
_INVITE_THREAD_TTL_SECONDS = 28 * 24 * 60 * 60
# The unfurl and the mention handlers both run inside Slack's 3-second ack budget, and `CACHES` sets no
# socket timeout, so these calls use the raw client with an explicit one.
_INVITE_THREAD_REDIS_TIMEOUT_SECONDS = 0.3


def build_followup_invite_text(
    integration: IntegrationRecord | None,
    *,
    utm_tags: str,
    ai_enabled: bool,
    subject: str | None = None,
) -> str | None:
    """mrkdwn nudging the channel to @PostHog this report (or to set the bot up).

    Returns ``None`` when there's no Slack install or the org hasn't approved AI data processing —
    we don't nudge people toward the AI bot when their org hasn't opted into AI. Plain-text variant
    used where Slack only accepts mrkdwn (e.g. a gallery upload's ``initial_comment``).

    The caller resolves ``ai_enabled`` rather than this function reading it off the integration,
    for two reasons. Reading it costs two foreign-key traversals, which would raise
    ``SynchronousOnlyOperation`` on the async delivery path in products/exports. And a caller that
    enforces the consent earlier can say so instead of paying the lookup again.

    ``utm_tags`` attributes an install that starts from the setup link, so each caller passes the
    campaign that names its own surface.

    ``subject`` names what the reader would be asking about, for a surface that isn't a report.
    The unfurl path passes the resource it just expanded, so the line reads "dig into this
    dashboard" rather than naming a report the reader never saw.
    """
    if integration is None or not ai_enabled:
        return None
    if bot_is_ready(integration):
        return f"💬 Reply in this thread and mention *@PostHog* with a question to dig into {subject or 'this report'}."
    return f"💬 <{BOT_SETUP_DOCS_URL}?{utm_tags}|Set up the @PostHog bot> to ask follow-up questions about {subject or 'your reports'} here."


def build_followup_invite(
    integration: IntegrationRecord | None,
    *,
    utm_tags: str,
    ai_enabled: bool,
    subject: str | None = None,
) -> dict[str, Any] | None:
    """Slack context block nudging the channel to @PostHog this report (or to set the bot up).

    Returns ``None`` in the same cases as ``build_followup_invite_text``.
    """
    text = build_followup_invite_text(integration, utm_tags=utm_tags, ai_enabled=ai_enabled, subject=subject)
    if text is None:
        return None
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text}]}


def followup_invite_variant(integration: IntegrationRecord) -> FollowupInviteVariant:
    """Which line ``build_followup_invite`` shows this install: the mention invite or the setup link."""
    return "mention" if bot_is_ready(integration) else "setup"


def build_alert_followup_invite(integration: IntegrationRecord, *, ai_enabled: bool) -> dict[str, Any] | None:
    """The mention invite for the opening message of an alert, or ``None``.

    Unlike ``build_followup_invite``, this never falls back to the setup link: the flag gate admits only
    an install that can answer a mention.
    """
    if not ai_enabled or not is_slack_app_alert_followup_invite_enabled(integration):
        return None
    return build_followup_invite(
        integration, utm_tags=_ALERT_INVITE_UTM_TAGS, ai_enabled=ai_enabled, subject="this alert"
    )


def _invite_thread_key(slack_team_id: str, channel: str, thread_ts: str) -> str:
    return f"slack_app:followup_invite_thread:v1:{slack_team_id}:{channel}:{thread_ts}"


def _invite_thread_client() -> Any:
    return get_client(
        socket_timeout=_INVITE_THREAD_REDIS_TIMEOUT_SECONDS,
        socket_connect_timeout=_INVITE_THREAD_REDIS_TIMEOUT_SECONDS,
    )


def record_followup_invite_shown(
    integration: WorkspaceIntegration,
    *,
    surface: SlackFollowupInviteSurface,
    variant: FollowupInviteVariant,
    channel: str,
    thread_ts: str,
) -> None:
    """Capture that an invite was shown, and remember its thread so a mention there names the surface.

    Only the mention variant remembers its thread, because the setup link cannot lead to a mention there.
    Never raises, so a caller can record after its message is already posted.
    """
    slack_team_id = integration.integration_id
    if variant == "mention":
        try:
            _invite_thread_client().set(
                _invite_thread_key(slack_team_id, channel, thread_ts), surface.value, ex=_INVITE_THREAD_TTL_SECONDS
            )
        except Exception:
            logger.warning("slack_app_followup_invite_thread_record_failed", channel=channel, exc_info=True)
    capture_slack_event(
        integration,
        "slack app followup invite shown",
        followup_invite_surface=surface.value,
        followup_invite_variant=variant,
        slack_channel=channel,
        slack_session_id=slack_session_id(slack_team_id, channel, thread_ts),
    )


def followup_invite_surface_for_thread(slack_team_id: str, channel: str, thread_ts: str) -> str | None:
    """The surface whose invite opened this thread, or ``None`` when no invite did or Redis cannot say."""
    try:
        surface = _invite_thread_client().get(_invite_thread_key(slack_team_id, channel, thread_ts))
    except Exception:
        logger.warning("slack_app_followup_invite_thread_lookup_failed", channel=channel, exc_info=True)
        return None
    if isinstance(surface, bytes):
        return surface.decode()
    return surface
