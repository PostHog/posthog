from django.conf import settings

from asgiref.sync import async_to_sync
from celery import shared_task
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

from posthog.celery_queues import CeleryQueue
from posthog.models import Team
from posthog.models.integration.github_readiness import GitHubAccessUnavailable, GitHubReadinessStatus
from posthog.models.scoping import with_team_scope
from posthog.scoping_audit import skip_team_scope_audit
from posthog.temporal.common.client import async_connect

from products.signals.backend.daily_limit import daily_report_limit_gate
from products.signals.backend.github_disconnect import clear_disconnect_after_reconnect, pending_github_disconnect
from products.signals.backend.github_optional import ResearchAccessPolicy
from products.signals.backend.github_readiness import check_report_github_readiness, github_blocked_reports
from products.signals.backend.models import SignalReport
from products.signals.backend.quota import self_driving_quota_gate
from products.signals.backend.temporal.summary import SignalReportSummaryWorkflow, summary_execution_timeout
from products.signals.backend.temporal.types import SignalReportSummaryWorkflowInputs
from products.tasks.backend.facade.github_readiness import get_team_github_readiness

RECOVERY_BATCH_SIZE = 25
SWEEP_TEAM_BATCH_SIZE = 100
SWEEP_DISPATCH_EXPIRY_SECONDS = 15 * 60


@shared_task(queue=CeleryQueue.LONG_RUNNING.value, ignore_result=True, soft_time_limit=60, time_limit=90)
@skip_team_scope_audit
def sweep_github_outage_reports(after_team_id: int = 0) -> None:
    team_ids = list(
        SignalReport.objects.filter(
            github_blocked_reports(),
            research_blocked_reason=GitHubReadinessStatus.TEMPORARILY_UNAVAILABLE,
            team_id__gt=after_team_id,
        )
        .order_by("team_id")
        .values_list("team_id", flat=True)
        .distinct()[:SWEEP_TEAM_BATCH_SIZE]
    )
    for team_id in team_ids:
        resume_github_blocked_reports.apply_async(
            args=(team_id,), kwargs={"temporary_only": True}, expires=SWEEP_DISPATCH_EXPIRY_SECONDS
        )
    if len(team_ids) == SWEEP_TEAM_BATCH_SIZE:
        sweep_github_outage_reports.delay(after_team_id=team_ids[-1])


async def start_recovered_report(team_id: int, report_id: str) -> None:
    client = await async_connect()
    await client.start_workflow(
        "signal-report-summary",
        SignalReportSummaryWorkflowInputs(team_id=team_id, report_id=report_id, github_recovery=True),
        id=SignalReportSummaryWorkflow.workflow_id_for(team_id, report_id),
        task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        execution_timeout=summary_execution_timeout(),
    )


def _blocked_report_page(
    team_id: int, after_report_id: str | None, retry_report_ids: list[str] | None, *, temporary_only: bool
) -> list[str]:
    reports = SignalReport.objects.filter(github_blocked_reports(), team_id=team_id)
    if temporary_only:
        reports = reports.filter(research_blocked_reason=GitHubReadinessStatus.TEMPORARILY_UNAVAILABLE)
    if retry_report_ids is not None:
        reports = reports.filter(pk__in=retry_report_ids)
    if after_report_id:
        reports = reports.filter(id__gt=after_report_id)
    return [str(report_id) for report_id in reports.order_by("id").values_list("id", flat=True)[:RECOVERY_BATCH_SIZE]]


@shared_task(
    queue=CeleryQueue.LONG_RUNNING.value,
    ignore_result=True,
    soft_time_limit=240,
    time_limit=300,
    acks_late=True,
    reject_on_worker_lost=True,
    autoretry_for=(Exception,),
    retry_backoff=10,
    max_retries=5,
)
@with_team_scope()
def resume_github_blocked_reports(
    team_id: int,
    after_report_id: str | None = None,
    retry_report_ids: list[str] | None = None,
    *,
    temporary_only: bool = False,
) -> None:
    if temporary_only:
        if pending_github_disconnect(team_id):
            return
    elif not clear_disconnect_after_reconnect(team_id):
        return
    report_ids = _blocked_report_page(team_id, after_report_id, retry_report_ids, temporary_only=temporary_only)
    if not report_ids:
        return
    team = Team.objects.select_related("organization").get(pk=team_id)
    if (
        not team.organization.is_ai_data_processing_approved
        or self_driving_quota_gate(team).enforced
        or daily_report_limit_gate(team).limited
    ):
        return
    # Every new pause queues this scan. Stop here while GitHub is still down, because a pass over each
    # report for each pause makes a burst of pauses quadratic and repeats the blocked telemetry.
    verified_status = None
    if not ResearchAccessPolicy.enabled(team_id):
        readiness = get_team_github_readiness(team_id, verify=True)
        if readiness.status == GitHubReadinessStatus.TEMPORARILY_UNAVAILABLE and not temporary_only:
            raise GitHubAccessUnavailable(readiness.status)
        if readiness.status != GitHubReadinessStatus.READY:
            return
        verified_status = readiness.status if temporary_only else None
    _restart_blocked_reports(team_id, report_ids, verified_status=verified_status, temporary_only=temporary_only)
    if retry_report_ids is None and len(report_ids) == RECOVERY_BATCH_SIZE:
        resume_github_blocked_reports.delay(team_id, report_ids[-1], temporary_only=temporary_only)


def _restart_blocked_reports(
    team_id: int, report_ids: list[str], *, verified_status: GitHubReadinessStatus | None, temporary_only: bool
) -> None:
    still_running = []
    for report_id in report_ids:
        if check_report_github_readiness(team_id, report_id, reason=verified_status, recovery=True):
            try:
                async_to_sync(start_recovered_report)(team_id, report_id)
            except WorkflowAlreadyStartedError:
                # The original workflow can still be settling spend after it recorded the pause.
                still_running.append(report_id)
        elif (
            not temporary_only
            and SignalReport.objects.filter(
                team_id=team_id, id=report_id, research_blocked_reason=GitHubReadinessStatus.TEMPORARILY_UNAVAILABLE
            ).exists()
        ):
            raise GitHubAccessUnavailable(GitHubReadinessStatus.TEMPORARILY_UNAVAILABLE)
    if still_running:
        resume_github_blocked_reports.apply_async(
            kwargs={"team_id": team_id, "retry_report_ids": still_running, "temporary_only": temporary_only},
            countdown=60,
        )
