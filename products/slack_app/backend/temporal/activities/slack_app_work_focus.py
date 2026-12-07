from datetime import UTC, datetime

import structlog
from temporalio import activity

from products.slack_app.backend.temporal.types import SlackAppDailySummaryIndexInputs, SlackAppWorkFocusInputs

logger = structlog.get_logger(__name__)


@activity.defn
def find_slack_app_work_focus_activity(inputs: SlackAppWorkFocusInputs) -> str:
    from products.slack_app.backend.logic.daily_focus import (
        report_daily_focus_run,
        stop_daily_focus_without_installation,
    )
    from products.slack_app.backend.logic.onboarding.work_focus import (
        AGENT_STARTED,
        find_and_send_daily_focus,
        find_and_send_work_focus,
    )
    from products.slack_app.backend.services.workspace_integrations import get_workspace_integration

    integration = get_workspace_integration(inputs.integration_id, inputs.slack_team_id)
    if integration is None:
        logger.info("slack_app_work_focus_integration_gone", integration_id=inputs.integration_id)
        if inputs.since is not None:
            stop_daily_focus_without_installation(inputs.slack_team_id, inputs.slack_user_id, inputs.integration_id)
        return "integration_gone"
    if inputs.since is not None:
        # A daily run queued before runs carried their claimed time cannot bind its send claim, so it sends nothing.
        if inputs.run_at is None:
            outcome = "superseded"
        else:
            outcome = find_and_send_daily_focus(
                integration,
                inputs.slack_user_id,
                since=datetime.fromtimestamp(inputs.since, tz=UTC),
                run_at=datetime.fromtimestamp(inputs.run_at, tz=UTC),
            )
        # The agent workflow reports the run when it ends, so each run has one final outcome.
        if outcome != AGENT_STARTED:
            report_daily_focus_run(integration, inputs.slack_user_id, outcome)
        return outcome
    return find_and_send_work_focus(integration, inputs.slack_user_id)


@activity.defn
def run_slack_app_daily_focus_agent_activity(inputs: SlackAppWorkFocusInputs) -> str:
    from products.slack_app.backend.logic.daily_focus import person_zone, report_daily_focus_run
    from products.slack_app.backend.logic.onboarding.daily_focus_agent import run_daily_focus_agent
    from products.slack_app.backend.services.workspace_integrations import get_workspace_integration

    integration = get_workspace_integration(inputs.integration_id, inputs.slack_team_id)
    if integration is None or inputs.since is None or inputs.run_at is None:
        return "integration_gone"
    outcome = run_daily_focus_agent(
        integration,
        inputs.slack_user_id,
        since=datetime.fromtimestamp(inputs.since, tz=UTC),
        run_at=datetime.fromtimestamp(inputs.run_at, tz=UTC),
        zone=person_zone(integration, inputs.slack_user_id),
    )
    report_daily_focus_run(integration, inputs.slack_user_id, outcome)
    return outcome


@activity.defn
def run_slack_app_work_focus_agent_activity(inputs: SlackAppWorkFocusInputs) -> str:
    from products.slack_app.backend.logic.onboarding.daily_focus_agent import run_work_focus_agent
    from products.slack_app.backend.services.workspace_integrations import get_workspace_integration

    integration = get_workspace_integration(inputs.integration_id, inputs.slack_team_id)
    if integration is None:
        return "integration_gone"
    return run_work_focus_agent(integration, inputs.slack_user_id)


@activity.defn
def index_slack_app_daily_summary_activity(inputs: SlackAppDailySummaryIndexInputs) -> int:
    """Indexes nothing. The agent reads Slack itself, so no run needs a channel index. Workflows that started before
    the index step was patched out still schedule this activity, so it stays registered until they end."""
    return 0


@activity.defn
def claim_due_slack_app_daily_focus_activity() -> list[SlackAppWorkFocusInputs]:
    from django.utils import timezone

    from products.slack_app.backend.logic.daily_focus import claim_due_daily_focus

    return [
        SlackAppWorkFocusInputs(
            integration_id=due.integration_id,
            slack_team_id=due.slack_team_id,
            slack_user_id=due.slack_user_id,
            since=due.since,
            run_at=due.run_at,
        )
        for due in claim_due_daily_focus(timezone.now())
    ]
