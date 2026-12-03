"""Thin Celery shim that starts the signals Slack member sync workflow off the web request path."""

from __future__ import annotations

from celery import shared_task

from posthog.models.scoping import with_team_scope

from products.slack_app.backend.facade.api import WeakSlackMemberSyncTrigger


@shared_task(
    name="products.signals.backend.tasks.launch_slack_member_sync",
    ignore_result=True,
    autoretry_for=(Exception,),
    max_retries=3,
    default_retry_delay=30,
)
@with_team_scope()
def launch_slack_member_sync_task(
    team_id: int,
    integration_id: int,
    trigger: WeakSlackMemberSyncTrigger = "connect",
) -> None:
    from products.signals.backend.temporal.slack_member_sync import (
        start_signals_slack_member_sync,  # noqa: PLC0415 - keep Temporal client graph off Celery worker import path
    )

    start_signals_slack_member_sync(team_id=team_id, integration_id=integration_id, trigger=trigger)
