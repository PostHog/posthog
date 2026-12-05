"""Self-driving orchestration for Slack weak member syncs and weekly sweeps."""

from __future__ import annotations

from dataclasses import asdict
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

import structlog
from asgiref.sync import async_to_sync
from temporalio import activity, workflow
from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
)
from temporalio.common import RetryPolicy, WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

from posthog.dataclasses import frozen
from posthog.models import Team
from posthog.sync import database_sync_to_async
from posthog.temporal.common.client import sync_connect
from posthog.temporal.common.schedule import a_create_schedule, a_schedule_exists, a_update_schedule
from posthog.temporal.common.scoped import scoped_temporal
from posthog.temporal.common.utils import close_db_connections

from products.signals.backend.models import SignalReport, SignalTeamConfig
from products.signals.backend.scout_authorship import inbox_hidden_report_filter
from products.signals.backend.slack_dm_experiment import automatic_direct_messages_enabled
from products.signals.backend.slack_inbox_notifications import _team_notification_integration
from products.slack_app.backend.facade.api import WeakSlackMemberSyncTrigger, project_weak_slack_members_changed
from products.slack_app.backend.facade.temporal import (
    SYNC_WEAK_MEMBER_LINKS_TIMEOUT_SECONDS,
    SYNC_WEAK_MEMBER_LINKS_WORKFLOW_NAME,
    SyncWeakSlackMemberLinksInputs,
    SyncWeakSlackMemberLinksResult,
    weak_slack_member_sync_workflow_id,
)

logger = structlog.get_logger(__name__)

SYNC_WORKFLOW_NAME = "signals-slack-member-sync"
SWEEP_WORKFLOW_NAME = "signals-slack-member-sync-sweep"
SWEEP_SCHEDULE_ID = "signals-slack-member-sync-sweep-schedule"

_SYNC_WORKFLOW_TIMEOUT = timedelta(seconds=SYNC_WEAK_MEMBER_LINKS_TIMEOUT_SECONDS)
_SWEEP_BATCH_SIZE = 100
_SWEEP_BATCH_TIMEOUT = timedelta(minutes=5)
_SWEEP_WORKFLOW_TIMEOUT = timedelta(minutes=30)
_RESEND_REPORT_LOOKBACK_DAYS = 7
_RESEND_REPORT_LIMIT = 5
_RESEND_CHANNEL_WAIT_ATTEMPTS = 6
_RESEND_CHANNEL_WAIT_INTERVAL = timedelta(seconds=10)


def automatic_direct_messages_enabled_for_sync(team: Team) -> bool:
    """Whether automatic Slack report DMs are active for `team`."""
    return automatic_direct_messages_enabled(team)


@frozen
class SignalsSlackMemberSyncInputs:
    team_id: int
    integration_id: int
    trigger: WeakSlackMemberSyncTrigger = "connect"


@frozen
class ResendReportsAfterConnectInputs:
    team_id: int


@frozen
class ResendReportsAfterConnectResult:
    started: int = 0
    channel_ready: bool = True


@frozen
class SweepSlackMemberLinksInputs:
    pass


@frozen
class SweepSlackMemberLinksTarget:
    team_id: int
    integration_id: int


@frozen
class SweepSlackMemberLinksBatchInputs:
    after_team_id: int | None = None


@frozen
class SweepSlackMemberLinksBatchResult:
    targets: list[SweepSlackMemberLinksTarget]
    next_after_team_id: int | None = None


@frozen
class SweepSlackMemberLinksResult:
    started_workflows: int = 0


def _has_default_slack_notification_channel(team_id: int) -> bool:
    return (
        SignalTeamConfig.objects.filter(team_id=team_id)
        .exclude(default_slack_notification_channel__isnull=True)
        .exclude(default_slack_notification_channel="")
        .exists()
    )


def resend_unnotified_reports_after_slack_connect(team_id: int) -> int:
    """Restart inbox notification workflows for recent ready reports that never got a Slack card.

    Uses the workflow's deterministic id so any workflow still waiting on an implementation PR is
    left alone. Returns how many workflows were started.
    """
    cutoff = timezone.now() - timedelta(days=_RESEND_REPORT_LOOKBACK_DAYS)
    report_ids = [
        str(report_id)
        for report_id in SignalReport.objects.filter(
            team_id=team_id,
            status=SignalReport.Status.READY,
            inbox_notified_at__isnull=True,
            created_at__gte=cutoff,
        )
        .filter(inbox_hidden_report_filter(team_id))
        .order_by("-created_at")
        .values_list("id", flat=True)[:_RESEND_REPORT_LIMIT]
    ]
    if not report_ids:
        return 0

    from products.signals.backend.temporal.inbox_notification import (  # noqa: PLC0415
        InboxNotificationInput,
        SignalReportInboxNotificationWorkflow,
    )

    client = sync_connect()

    started = 0
    timeout = timedelta(seconds=settings.SIGNALS_INBOX_PR_NOTIFICATION_TIMEOUT_SECONDS + 600)
    for report_id in report_ids:
        try:
            async_to_sync(client.start_workflow)(
                SignalReportInboxNotificationWorkflow.run,
                InboxNotificationInput(team_id=team_id, report_id=report_id),
                id=SignalReportInboxNotificationWorkflow.workflow_id_for(team_id, report_id),
                task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
                execution_timeout=timeout,
            )
            started += 1
        except WorkflowAlreadyStartedError:
            continue
    return started


def _resend_reports_when_channel_ready(team_id: int) -> ResendReportsAfterConnectResult:
    if not _has_default_slack_notification_channel(team_id):
        return ResendReportsAfterConnectResult(started=0, channel_ready=False)
    started = resend_unnotified_reports_after_slack_connect(team_id)
    return ResendReportsAfterConnectResult(started=started, channel_ready=True)


def _find_stale_sync_targets_batch(after_team_id: int | None = None) -> SweepSlackMemberLinksBatchResult:
    configs_qs = (
        SignalTeamConfig.objects.exclude(default_slack_notification_channel__isnull=True)
        .exclude(default_slack_notification_channel="")
        .select_related("team", "team__organization")
        .order_by("team_id")
    )
    if after_team_id is not None:
        configs_qs = configs_qs.filter(team_id__gt=after_team_id)

    batch = list(configs_qs[:_SWEEP_BATCH_SIZE])
    if not batch:
        return SweepSlackMemberLinksBatchResult(targets=[], next_after_team_id=None)

    targets: list[SweepSlackMemberLinksTarget] = []
    for config in batch:
        if not automatic_direct_messages_enabled_for_sync(config.team):
            continue
        integration = _team_notification_integration(config.team_id, config)
        if integration is None:
            continue
        if project_weak_slack_members_changed(config.team, integration.id):
            targets.append(SweepSlackMemberLinksTarget(team_id=config.team_id, integration_id=integration.id))

    next_cursor = batch[-1].team_id if len(batch) == _SWEEP_BATCH_SIZE else None
    return SweepSlackMemberLinksBatchResult(targets=targets, next_after_team_id=next_cursor)


@activity.defn
@scoped_temporal()
@close_db_connections
async def resend_unnotified_reports_after_slack_connect_activity(
    inputs: ResendReportsAfterConnectInputs,
) -> ResendReportsAfterConnectResult:
    return await database_sync_to_async(_resend_reports_when_channel_ready, thread_sensitive=False)(inputs.team_id)


@activity.defn
@scoped_temporal()
@close_db_connections
async def find_stale_slack_member_sync_targets_activity(
    inputs: SweepSlackMemberLinksBatchInputs,
) -> SweepSlackMemberLinksBatchResult:
    return await database_sync_to_async(_find_stale_sync_targets_batch, thread_sensitive=False)(inputs.after_team_id)


@workflow.defn(name=SYNC_WORKFLOW_NAME)
class SignalsSlackMemberSyncWorkflow:
    @staticmethod
    def workflow_id_for(team_id: int, integration_id: int) -> str:
        return f"signals-slack-member-sync:{team_id}:{integration_id}"

    @workflow.run
    async def run(self, inputs: SignalsSlackMemberSyncInputs) -> SyncWeakSlackMemberLinksResult:
        result = await workflow.execute_child_workflow(
            SYNC_WEAK_MEMBER_LINKS_WORKFLOW_NAME,
            SyncWeakSlackMemberLinksInputs(
                team_id=inputs.team_id,
                integration_id=inputs.integration_id,
                trigger=inputs.trigger,
            ),
            id=weak_slack_member_sync_workflow_id(inputs.team_id, inputs.integration_id),
            task_queue=settings.TASKS_TASK_QUEUE,
            id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
            execution_timeout=_SYNC_WORKFLOW_TIMEOUT,
            result_type=SyncWeakSlackMemberLinksResult,
        )

        if result.status == "completed" and result.is_first_sync:
            for attempt in range(_RESEND_CHANNEL_WAIT_ATTEMPTS):
                resend_result = await workflow.execute_activity(
                    resend_unnotified_reports_after_slack_connect_activity,
                    ResendReportsAfterConnectInputs(team_id=inputs.team_id),
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=RetryPolicy(maximum_attempts=2),
                )
                if resend_result.channel_ready or attempt + 1 >= _RESEND_CHANNEL_WAIT_ATTEMPTS:
                    break
                await workflow.sleep(_RESEND_CHANNEL_WAIT_INTERVAL)

        return result


@workflow.defn(name=SWEEP_WORKFLOW_NAME)
class SweepSlackMemberLinksWorkflow:
    @workflow.run
    async def run(self, _inputs: SweepSlackMemberLinksInputs) -> SweepSlackMemberLinksResult:
        after_team_id: int | None = None
        started = 0

        while True:
            page = await workflow.execute_activity(
                find_stale_slack_member_sync_targets_activity,
                SweepSlackMemberLinksBatchInputs(after_team_id=after_team_id),
                start_to_close_timeout=_SWEEP_BATCH_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
            for target in page.targets:
                try:
                    await workflow.start_child_workflow(
                        SYNC_WEAK_MEMBER_LINKS_WORKFLOW_NAME,
                        SyncWeakSlackMemberLinksInputs(
                            team_id=target.team_id,
                            integration_id=target.integration_id,
                            trigger="weekly",
                        ),
                        id=weak_slack_member_sync_workflow_id(target.team_id, target.integration_id),
                        task_queue=settings.TASKS_TASK_QUEUE,
                        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
                        parent_close_policy=workflow.ParentClosePolicy.ABANDON,
                        execution_timeout=_SYNC_WORKFLOW_TIMEOUT,
                    )
                    started += 1
                except WorkflowAlreadyStartedError:
                    continue

            if page.next_after_team_id is None:
                break
            after_team_id = page.next_after_team_id
            await workflow.sleep(timedelta(seconds=5))

        return SweepSlackMemberLinksResult(started_workflows=started)


async def a_start_signals_slack_member_sync(
    client: Client,
    *,
    team_id: int,
    integration_id: int,
    trigger: WeakSlackMemberSyncTrigger = "connect",
) -> bool:
    """Start `SignalsSlackMemberSyncWorkflow`, ignoring an already-running sync."""
    workflow_id = SignalsSlackMemberSyncWorkflow.workflow_id_for(team_id, integration_id)
    try:
        await client.start_workflow(
            SignalsSlackMemberSyncWorkflow.run,
            SignalsSlackMemberSyncInputs(
                team_id=team_id,
                integration_id=integration_id,
                trigger=trigger,
            ),
            id=workflow_id,
            task_queue=settings.SELF_DRIVING_TASK_QUEUE,
            id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
            id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
            execution_timeout=_SYNC_WORKFLOW_TIMEOUT,
        )
    except WorkflowAlreadyStartedError:
        logger.info(
            "signals_slack_member_sync_already_running",
            team_id=team_id,
            integration_id=integration_id,
            workflow_id=workflow_id,
        )
        return False
    return True


def start_signals_slack_member_sync(
    *,
    team_id: int,
    integration_id: int,
    trigger: WeakSlackMemberSyncTrigger = "connect",
) -> bool:
    return async_to_sync(a_start_signals_slack_member_sync)(
        sync_connect(),
        team_id=team_id,
        integration_id=integration_id,
        trigger=trigger,
    )


async def create_slack_member_sync_sweep_schedule(client: Client) -> None:
    """Create or update the weekly Slack member sync sweep on the self-driving task queue."""
    schedule = Schedule(
        action=ScheduleActionStartWorkflow(
            SWEEP_WORKFLOW_NAME,
            asdict(SweepSlackMemberLinksInputs()),
            id=SWEEP_SCHEDULE_ID,
            task_queue=settings.SELF_DRIVING_TASK_QUEUE,
            execution_timeout=_SWEEP_WORKFLOW_TIMEOUT,
        ),
        spec=ScheduleSpec(cron_expressions=["15 6 * * 1"]),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
    )
    if await a_schedule_exists(client, SWEEP_SCHEDULE_ID):
        await a_update_schedule(client, SWEEP_SCHEDULE_ID, schedule, keep_paused=True)
    else:
        await a_create_schedule(client, SWEEP_SCHEDULE_ID, schedule, trigger_immediately=False)
