"""Temporal workflow and activities for syncing weak PostHog -> Slack member links on `TASKS_TASK_QUEUE`."""

from __future__ import annotations

from datetime import timedelta

from django.conf import settings

import structlog
from asgiref.sync import async_to_sync
from temporalio import activity, workflow
from temporalio.client import Client
from temporalio.common import RetryPolicy, WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

from posthog.dataclasses import frozen
from posthog.sync import database_sync_to_async
from posthog.temporal.common.client import sync_connect
from posthog.temporal.common.heartbeat import Heartbeater
from posthog.temporal.common.scoped import scoped_temporal
from posthog.temporal.common.utils import close_db_connections

from products.slack_app.backend.services.weak_member_resolution import (
    WeakSlackMemberSyncBatchResult,
    WeakSlackMemberSyncStatus,
    WeakSlackMemberSyncTrigger,
    capture_weak_slack_member_sync_finished,
    sync_weak_slack_member_links,
)

logger = structlog.get_logger(__name__)

SYNC_WEAK_MEMBER_LINKS_WORKFLOW_NAME: str = "slack-app-sync-weak-member-links"

_SYNC_BATCH_TIMEOUT = timedelta(minutes=5)
_SYNC_BATCH_HEARTBEAT_TIMEOUT = timedelta(minutes=2)
SYNC_WEAK_MEMBER_LINKS_TIMEOUT_SECONDS: int = 2 * 60 * 60
_SYNC_WEAK_MEMBER_LINKS_TIMEOUT = timedelta(seconds=SYNC_WEAK_MEMBER_LINKS_TIMEOUT_SECONDS)
_MAX_SYNC_BATCHES = 100
_MAX_RATE_LIMIT_RETRIES = 5


def weak_slack_member_sync_workflow_id(team_id: int, integration_id: int) -> str:
    return f"slack-app-sync-weak-member-links:{team_id}:{integration_id}"


@frozen
class SyncWeakSlackMemberLinksInputs:
    team_id: int
    integration_id: int
    trigger: WeakSlackMemberSyncTrigger = "connect"


@frozen
class SyncWeakSlackMemberBatchInputs:
    team_id: int
    integration_id: int
    trigger: WeakSlackMemberSyncTrigger
    after_user_id: int | None = None
    is_first_sync: bool | None = None
    resumed: bool = False


@frozen
class RecordWeakSlackMemberSyncFinishedInputs:
    team_id: int
    integration_id: int
    trigger: WeakSlackMemberSyncTrigger
    status: WeakSlackMemberSyncStatus
    candidates: int
    matched: int


@frozen
class SyncWeakSlackMemberLinksResult:
    status: WeakSlackMemberSyncStatus
    candidates: int = 0
    matched: int = 0
    processed: int = 0
    is_first_sync: bool = False


@activity.defn
@scoped_temporal()
@close_db_connections
async def sync_weak_slack_member_links_batch_activity(
    inputs: SyncWeakSlackMemberBatchInputs,
) -> WeakSlackMemberSyncBatchResult:
    async with Heartbeater():
        return await database_sync_to_async(sync_weak_slack_member_links, thread_sensitive=False)(
            team_id=inputs.team_id,
            integration_id=inputs.integration_id,
            trigger=inputs.trigger,
            after_user_id=inputs.after_user_id,
            is_first_sync=inputs.is_first_sync,
            resumed=inputs.resumed,
        )


@activity.defn
@scoped_temporal()
@close_db_connections
async def record_weak_slack_member_sync_finished_activity(
    inputs: RecordWeakSlackMemberSyncFinishedInputs,
) -> None:
    await database_sync_to_async(capture_weak_slack_member_sync_finished, thread_sensitive=False)(
        inputs.team_id,
        integration_id=inputs.integration_id,
        trigger=inputs.trigger,
        status=inputs.status,
        candidates=inputs.candidates,
        matched=inputs.matched,
    )


@workflow.defn(name=SYNC_WEAK_MEMBER_LINKS_WORKFLOW_NAME)
class SyncWeakSlackMemberLinksWorkflow:
    @staticmethod
    def workflow_id_for(team_id: int, integration_id: int) -> str:
        return weak_slack_member_sync_workflow_id(team_id, integration_id)

    @workflow.run
    async def run(self, inputs: SyncWeakSlackMemberLinksInputs) -> SyncWeakSlackMemberLinksResult:
        after_user_id: int | None = None
        is_first_sync: bool | None = None
        resumed = False
        rate_limit_retries = 0
        total_processed = 0
        last_result: WeakSlackMemberSyncBatchResult | None = None

        for _ in range(_MAX_SYNC_BATCHES):
            result = await workflow.execute_activity(
                sync_weak_slack_member_links_batch_activity,
                SyncWeakSlackMemberBatchInputs(
                    team_id=inputs.team_id,
                    integration_id=inputs.integration_id,
                    trigger=inputs.trigger,
                    after_user_id=after_user_id,
                    is_first_sync=is_first_sync,
                    resumed=resumed,
                ),
                start_to_close_timeout=_SYNC_BATCH_TIMEOUT,
                heartbeat_timeout=_SYNC_BATCH_HEARTBEAT_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
            last_result = result
            total_processed += result.processed
            if is_first_sync is None:
                is_first_sync = result.is_first_sync

            if result.status == "more" and result.next_after_user_id is not None:
                after_user_id = result.next_after_user_id
                resumed = False
                rate_limit_retries = 0
                continue

            if result.status == "rate_limited" and rate_limit_retries < _MAX_RATE_LIMIT_RETRIES:
                wait_seconds = result.retry_after_seconds or 60
                workflow.logger.info(
                    "Slack weak member sync rate limited, sleeping before resume",
                    extra={
                        "team_id": inputs.team_id,
                        "integration_id": inputs.integration_id,
                        "wait_seconds": wait_seconds,
                        "attempt": rate_limit_retries + 1,
                    },
                )
                await workflow.sleep(timedelta(seconds=wait_seconds))
                after_user_id = result.next_after_user_id
                resumed = True
                rate_limit_retries += 1
                continue

            break

        assert last_result is not None
        final_status: WeakSlackMemberSyncStatus = last_result.status
        if final_status in ("completed", "error", "rate_limited"):
            await workflow.execute_activity(
                record_weak_slack_member_sync_finished_activity,
                RecordWeakSlackMemberSyncFinishedInputs(
                    team_id=inputs.team_id,
                    integration_id=inputs.integration_id,
                    trigger=inputs.trigger,
                    status=final_status,
                    candidates=last_result.candidates,
                    matched=last_result.matched,
                ),
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=2),
            )

        return SyncWeakSlackMemberLinksResult(
            status=final_status,
            candidates=last_result.candidates,
            matched=last_result.matched,
            processed=total_processed,
            is_first_sync=bool(is_first_sync),
        )


async def a_start_weak_slack_member_sync(
    client: Client,
    *,
    team_id: int,
    integration_id: int,
    trigger: WeakSlackMemberSyncTrigger = "connect",
) -> bool:
    """Start `SyncWeakSlackMemberLinksWorkflow` on `TASKS_TASK_QUEUE`, ignoring an already-running sync."""
    workflow_id = weak_slack_member_sync_workflow_id(team_id, integration_id)
    try:
        await client.start_workflow(
            SyncWeakSlackMemberLinksWorkflow.run,
            SyncWeakSlackMemberLinksInputs(
                team_id=team_id,
                integration_id=integration_id,
                trigger=trigger,
            ),
            id=workflow_id,
            task_queue=settings.TASKS_TASK_QUEUE,
            id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
            id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
            execution_timeout=_SYNC_WEAK_MEMBER_LINKS_TIMEOUT,
        )
    except WorkflowAlreadyStartedError:
        logger.info(
            "slack_weak_member_sync_already_running",
            team_id=team_id,
            integration_id=integration_id,
            workflow_id=workflow_id,
        )
        return False
    return True


def start_weak_slack_member_sync(
    *,
    team_id: int,
    integration_id: int,
    trigger: WeakSlackMemberSyncTrigger = "connect",
) -> bool:
    return async_to_sync(a_start_weak_slack_member_sync)(
        sync_connect(),
        team_id=team_id,
        integration_id=integration_id,
        trigger=trigger,
    )
