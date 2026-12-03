from django.core.cache import cache
from django.utils import timezone

from celery import shared_task
from structlog import get_logger

from posthog.email import EMAIL_TASK_KWARGS
from posthog.models.scoping import with_team_scope
from posthog.scoping_audit import skip_team_scope_audit
from posthog.tasks.utils import CeleryQueue

from products.workflows.backend.services.first_real_sends import capture_first_real_sends
from products.workflows.backend.services.messaging_failure_digest import send_due_digests
from products.workflows.backend.services.workflow_email_health import sweep_workflow_email_health
from products.workflows.backend.services.workflow_email_senders import (
    notify_unusable_email_senders,
    send_unusable_email_sender_notice,
)
from products.workflows.backend.services.workflow_failing_sweep import sweep_failing_workflows

logger = get_logger(__name__)

FIRST_REAL_SENDS_LOCK_KEY = "workflows_first_real_sends_running"
FIRST_REAL_SENDS_LOCK_TIMEOUT_SECONDS = 6 * 60 * 60


@shared_task(ignore_result=True, queue=CeleryQueue.LONG_RUNNING.value)
def sweep_workflow_email_deliverability() -> None:
    """Pause the email of any workflow whose spam complaint or hard bounce rate breaches a
    threshold. Off by default: see WORKFLOW_EMAIL_AUTO_PAUSE_ENFORCE."""
    applied = sweep_workflow_email_health()
    if applied:
        logger.warning("workflow_email_auto_pause_sweep_applied", paused=len(applied))


@shared_task(ignore_result=True, queue=CeleryQueue.LONG_RUNNING.value)
@skip_team_scope_audit
def capture_workflow_first_real_sends() -> None:
    if not cache.add(FIRST_REAL_SENDS_LOCK_KEY, "running", timeout=FIRST_REAL_SENDS_LOCK_TIMEOUT_SECONDS):
        logger.info("workflows_first_real_sends_already_running")
        return
    try:
        capture_first_real_sends(now=timezone.now())
    finally:
        cache.delete(FIRST_REAL_SENDS_LOCK_KEY)


@shared_task(ignore_result=True, queue=CeleryQueue.LONG_RUNNING.value)
@skip_team_scope_audit
def notify_unusable_workflow_email_senders() -> None:
    notify_unusable_email_senders(
        lambda team_id, workflow_id: send_workflow_email_sender_unusable_notice.delay(
            team_id=team_id, workflow_id=workflow_id
        )
    )


@shared_task(**EMAIL_TASK_KWARGS)
@with_team_scope()
def send_workflow_email_sender_unusable_notice(team_id: int, workflow_id: str) -> None:
    send_unusable_email_sender_notice(team_id, workflow_id)


@shared_task(ignore_result=True, queue=CeleryQueue.LONG_RUNNING.value)
@skip_team_scope_audit
def sweep_failing_workflow_runs() -> None:
    result = sweep_failing_workflows(timezone.now())
    logger.info("messaging_failure_sweep_finished", failing=result.failing, recovered=result.recovered)


@shared_task(ignore_result=True, queue=CeleryQueue.LONG_RUNNING.value)
@skip_team_scope_audit
def send_messaging_failure_digests() -> None:
    sent = send_due_digests(timezone.now())
    logger.info("messaging_failure_digests_sent", sent=sent)
