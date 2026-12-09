"""Stopping the agent in a thread from Slack's native stop button.

A stop sends the agent the same `cancel` command as the Stop button in PostHog Desktop and PostHog AI.
The command interrupts the turn in progress, and the run and its sandbox stay alive. The next message in
the thread continues the same session with all its context. Cancelling the whole run would end the
session, and the next message would start a new run that has only a summary of the old one.

Every member of the channel sees the button, so the clicker must resolve to a PostHog user with access
to the task's project. The stop runs as that user.

Slack stops the streamed messages of the session by itself, but it leaves the session `processing`.
So a stop that takes, or a run that already finished, moves the session to `active` here. A refused or
failed stop leaves it `processing`, because the agent still works and someone can click again.
"""

import structlog

logger = structlog.get_logger(__name__)

NO_ACCESS = "Only members of this task's PostHog project can stop the agent."
ALREADY_FINISHED = "This task has already finished."
STOP_FAILED = "Couldn't stop the agent. Try again, or stop it from the task page in PostHog."


def stopped_note(slack_user_id: str) -> str:
    return f"<@{slack_user_id}> stopped the agent. Mention me in this thread to continue."


def stop_agent_in_thread(*, slack_team_id: str, channel: str, thread_ts: str, slack_user_id: str) -> None:
    from posthog.models.integration import SlackIntegration

    from products.slack_app.backend.analytics import capture_slack_event
    from products.slack_app.backend.api import SLACK_INTEGRATION_KIND, _post_slack_user_ephemeral
    from products.slack_app.backend.models import SlackThreadTaskMapping
    from products.slack_app.backend.services.agent_sessions import SESSION_ACTIVE, set_agent_session_status
    from products.slack_app.backend.services.integration_resolver import load_integrations, resolve_user_for_workspace
    from products.slack_app.backend.services.workspace_integrations import get_workspace_integration
    from products.tasks.backend.facade import api as tasks_api

    mapping = (
        SlackThreadTaskMapping.objects.filter(slack_workspace_id=slack_team_id, channel=channel, thread_ts=thread_ts)
        .select_related("task_run")
        .first()
    )
    integration = get_workspace_integration(mapping.integration_id, slack_team_id) if mapping else None
    if mapping is None or integration is None:
        logger.info("slack_app_stop_no_task", slack_team_id=slack_team_id)
        return
    run = mapping.task_run
    slack = SlackIntegration(integration)

    def reply(text: str) -> None:
        _post_slack_user_ephemeral(slack, channel, slack_user_id, thread_ts, text)

    def capture(outcome: str, **props: object) -> None:
        capture_slack_event(
            integration,
            "slack app agent stop requested",
            slack_user_id=slack_user_id,
            outcome=outcome,
            task_id=str(run.task_id),
            task_run_id=str(run.id),
            **props,
        )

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
        capture("no_access")
        reply(NO_ACCESS)
        return

    if run.is_terminal:
        capture("already_finished", posthog_user=user)
        set_agent_session_status(integration, channel, thread_ts, SESSION_ACTIVE, only_if_enabled=False)
        reply(ALREADY_FINISHED)
        return

    try:
        auth_token = tasks_api.create_sandbox_connection_token(run.id, user.id, user.distinct_id)
        stopped = tasks_api.send_cancel(run.id, auth_token=auth_token).success
    except Exception:
        logger.exception("slack_app_stop_cancel_failed", task_run_id=str(run.id))
        stopped = False
    capture("stopped" if stopped else "failed", posthog_user=user)

    if not stopped:
        reply(STOP_FAILED)
        return
    set_agent_session_status(integration, channel, thread_ts, SESSION_ACTIVE, only_if_enabled=False)
    # Posted where the whole thread sees it, so that the other people in the thread know why the
    # agent stopped and who stopped it.
    try:
        slack.client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=stopped_note(slack_user_id))
    except Exception:
        logger.warning("slack_app_stop_note_failed", exc_info=True)
