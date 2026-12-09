"""Slack agent sessions for the threads the agent works in, so that Slack shows its native stop button.

While a thread's session is `processing`, Slack shows a "Working..." indicator with a stop button, if
the app subscribes to the `agent_session_stopped` event. `agents.sessions.setStatus` creates the session
on the first call, so this needs no streamed reply. The session goes `processing` where a turn adds the
working reaction, and `active` where the turn removes it.

A session that stays `processing` moves to `active` by itself after one hour. So a turn end that this
module misses costs a stale indicator at most, and a turn longer than one hour loses the button.
"""

import structlog

from posthog.integrations import IntegrationRecord
from posthog.models.integration import SlackIntegration

from products.slack_app.backend.feature_flags import is_slack_app_stop_button_enabled

logger = structlog.get_logger(__name__)

SESSION_PROCESSING = "processing"
SESSION_ACTIVE = "active"


def set_agent_session_status(
    integration: IntegrationRecord, channel: str, thread_ts: str, status: str, *, only_if_enabled: bool = True
) -> None:
    """Best-effort. A workspace without agent sessions answers `feature_disabled`, which must not cost the turn.

    The gate keeps sessions, and with them the button, away from workspaces outside the rollout. A stop
    passes ``only_if_enabled=False``, because the click proves the session exists: a streamed reply
    creates one in any workspace.
    """
    if only_if_enabled and not is_slack_app_stop_button_enabled(integration):
        return
    try:
        SlackIntegration(integration).client.agents_sessions_setStatus(
            channel_id=channel, thread_ts=thread_ts, status=status
        )
    except Exception as e:
        logger.warning("slack_app_agent_session_status_failed", status=status, error=str(e))
