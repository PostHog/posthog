"""Stopping the task behind a thread from the menu under a reply.

A stop is the same cancel the task page sends: it interrupts the agent's turn, tells the run's
workflow to finish as cancelled, and lets that workflow clean up the sandbox. It is not a kill.
A terminated workflow would skip that clean-up and leave the run marked as running. The next
mention in the thread starts a new run, which the mention flow already resumes from a cancelled one.

The menu is on a reply that every reader of the thread can see, so the clicker must resolve to a
PostHog user with access to the task's project. The stop runs as that user.
"""

from typing import Any

import structlog

from products.slack_app.backend.logic.fork.menu import clicked_integration_id

logger = structlog.get_logger(__name__)

STOP_CANCEL_SOURCE = "slack_stop_button"

NOTHING_TO_STOP = "There's no task in this thread to stop."
NO_ACCESS = "Only members of this task's PostHog project can stop it."
ALREADY_STOPPED = "This task has already finished or stopped."
STOP_FAILED = "Couldn't stop this task. Try again, or stop it from the task page in PostHog."


def stopped_note(slack_user_id: str) -> str:
    return f"<@{slack_user_id}> stopped this task. Mention me in this thread to continue."


def stop_thread_task(payload: dict[str, Any]) -> None:
    from posthog.models.integration import SlackIntegration

    from products.slack_app.backend.analytics import capture_slack_event
    from products.slack_app.backend.api import SLACK_INTEGRATION_KIND, _post_slack_user_ephemeral
    from products.slack_app.backend.feature_flags import is_slack_app_stop_button_enabled
    from products.slack_app.backend.models import SlackThreadTaskMapping
    from products.slack_app.backend.services.integration_resolver import load_integrations, resolve_user_for_workspace
    from products.slack_app.backend.services.workspace_integrations import get_workspace_integration
    from products.tasks.backend.facade import cancellation as tasks_cancellation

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

    try:
        outcome, _ = tasks_cancellation.cancel_task_run(
            run.id,
            run.task_id,
            run.team_id,
            reason="Stopped from Slack",
            source=STOP_CANCEL_SOURCE,
            requested_by_user_id=user.id,
            requested_by_distinct_id=user.distinct_id,
        )
    except Exception:
        logger.exception("slack_app_stop_cancel_failed", task_run_id=str(run.id))
        outcome = "error"
    capture(outcome, posthog_user=user, task_id=str(run.task_id), task_run_id=str(run.id))

    if outcome == "accepted":
        # Posted where the whole thread sees it, because a cancelled run posts nothing in Slack, and
        # without this note the other people in the thread see the agent go quiet with no reason.
        try:
            slack.client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=stopped_note(slack_user_id))
        except Exception:
            logger.warning("slack_app_stop_note_failed", exc_info=True)
    elif outcome == "already_terminal":
        reply(ALREADY_STOPPED)
    else:
        logger.warning("slack_app_stop_refused", task_run_id=str(run.id), outcome=outcome)
        reply(STOP_FAILED)
