"""Stopping the agent in a thread from the menu under a reply.

A stop sends the agent the same `cancel` command as the Stop button in PostHog Desktop and PostHog AI.
The command interrupts the turn in progress, and the run and its sandbox stay alive. The next message in
the thread continues the same session with all its context. Cancelling the whole run would end the
session, and the next message would start a new run that has only a summary of the old one.

The menu is on a reply that every reader of the thread can see, so the clicker must resolve to a
PostHog user with access to the task's project. The stop runs as that user.
"""

from typing import Any

import structlog

from products.slack_app.backend.logic.fork.menu import clicked_integration_id

logger = structlog.get_logger(__name__)

NOTHING_TO_STOP = "There's no agent working in this thread."
NO_ACCESS = "Only members of this task's PostHog project can stop the agent."
ALREADY_FINISHED = "This task has already finished."
STOP_FAILED = "Couldn't stop the agent. Try again, or stop it from the task page in PostHog."


def stopped_note(slack_user_id: str) -> str:
    return f"<@{slack_user_id}> stopped the agent. Mention me in this thread to continue."


def stop_thread_task(payload: dict[str, Any]) -> None:
    from posthog.models.integration import SlackIntegration

    from products.slack_app.backend.analytics import capture_slack_event
    from products.slack_app.backend.api import SLACK_INTEGRATION_KIND, _post_slack_user_ephemeral
    from products.slack_app.backend.feature_flags import is_slack_app_stop_button_enabled
    from products.slack_app.backend.models import SlackThreadTaskMapping
    from products.slack_app.backend.services.integration_resolver import load_integrations, resolve_user_for_workspace
    from products.slack_app.backend.services.workspace_integrations import get_workspace_integration
    from products.tasks.backend.facade import api as tasks_api

    channel = (payload.get("channel") or {}).get("id")
    message = payload.get("message") or {}
    thread_ts = message.get("thread_ts") or message.get("ts")
    slack_user_id = (payload.get("user") or {}).get("id")
    slack_team_id = (payload.get("team") or {}).get("id")
    if not (channel and thread_ts and slack_user_id and slack_team_id):
        logger.warning("slack_app_stop_missing_payload_fields")
        return

    integration = get_workspace_integration(clicked_integration_id(payload), slack_team_id)
    # A menu posted while the flag was on stays inert once the flag is off.
    if integration is None or not is_slack_app_stop_button_enabled(integration):
        return
    slack = SlackIntegration(integration)

    def reply(text: str) -> None:
        _post_slack_user_ephemeral(slack, channel, slack_user_id, thread_ts, text)

    def capture(outcome: str, **props: object) -> None:
        capture_slack_event(
            integration, "slack app task stop requested", slack_user_id=slack_user_id, outcome=outcome, **props
        )

    mapping = (
        SlackThreadTaskMapping.objects.filter(integration_id=integration.id, channel=channel, thread_ts=thread_ts)
        .select_related("task_run")
        .first()
    )
    if mapping is None:
        capture("no_task")
        reply(NOTHING_TO_STOP)
        return
    run = mapping.task_run

    resolution = resolve_user_for_workspace(
        workspace_result=load_integrations(
            slack_team_id=slack_team_id,
            kinds=[SLACK_INTEGRATION_KIND],
            slack_user_id=slack_user_id,
            channel=channel,
            thread_ts=thread_ts,
        ),
        slack_team_id=slack_team_id,
        slack_user_id=slack_user_id,
    )
    user = resolution.user
    if user is None or mapping.integration_id not in {candidate.id for candidate in resolution.candidates}:
        capture("no_access", task_id=str(run.task_id), task_run_id=str(run.id))
        reply(NO_ACCESS)
        return

    if run.is_terminal:
        capture("already_finished", task_id=str(run.task_id), task_run_id=str(run.id))
        reply(ALREADY_FINISHED)
        return

    try:
        auth_token = tasks_api.create_sandbox_connection_token(run.id, user.id, user.distinct_id)
        stopped = tasks_api.send_cancel(run.id, auth_token=auth_token).success
    except Exception:
        logger.exception("slack_app_stop_cancel_failed", task_run_id=str(run.id))
        stopped = False
    capture("stopped" if stopped else "failed", posthog_user=user, task_id=str(run.task_id), task_run_id=str(run.id))

    if not stopped:
        reply(STOP_FAILED)
        return
    # Posted where the whole thread sees it, so that the other people in the thread know why the
    # agent stopped and who stopped it.
    try:
        slack.client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=stopped_note(slack_user_id))
    except Exception:
        logger.warning("slack_app_stop_note_failed", exc_info=True)
