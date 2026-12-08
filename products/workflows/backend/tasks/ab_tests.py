import html
from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone

from celery import shared_task
from structlog import get_logger

from posthog.email import EMAIL_TASK_KWARGS, EmailMessage, get_email_team_and_org_context, is_email_available
from posthog.helpers.email_utils import sanitize_display_name, sanitize_email_string
from posthog.models.scoping import with_team_scope
from posthog.scoping_audit import skip_team_scope_audit
from posthog.tasks.utils import CeleryQueue
from posthog.user_permissions import user_can_access_team

from products.notifications.backend.facade.api import (
    NotificationData,
    NotificationType,
    RecipientsResolver,
    TargetType,
    create_notification,
)
from products.workflows.backend.models import HogFlow
from products.workflows.backend.services.ab_test_autoship import autoship_workflow_ab_tests
from products.workflows.backend.services.broadcast_ab_test_judge import sweep_broadcast_ab_tests

logger = get_logger(__name__)

SCAN_LOCK_KEY = "workflow_ab_test_autoship_scan"
SCAN_LOCK_TIMEOUT = int(timedelta(hours=2).total_seconds())
BROADCAST_SWEEP_LOCK_KEY = "workflow_broadcast_ab_test_sweep"


@shared_task(ignore_result=True, queue=CeleryQueue.LONG_RUNNING.value)
@skip_team_scope_audit
def autoship_workflow_ab_tests_task() -> None:
    # A scan that outlasts the hour must not run twice, or both pay for the same queries.
    if not cache.add(SCAN_LOCK_KEY, True, timeout=SCAN_LOCK_TIMEOUT):
        return
    try:
        # Each notice goes out as its test ships, so a scan that dies partway loses none.
        for shipped in autoship_workflow_ab_tests(timezone.now()):
            notify_workflow_ab_test_shipped.delay(
                team_id=shipped.flow.team_id,
                hog_flow_id=str(shipped.flow.id),
                experiment_id=shipped.experiment_id,
                variant=shipped.variant,
                holdout=shipped.holdout,
                refused=shipped.refused,
            )
    finally:
        cache.delete(SCAN_LOCK_KEY)


@shared_task(ignore_result=True, queue=CeleryQueue.LONG_RUNNING.value)
@skip_team_scope_audit
def sweep_broadcast_ab_tests_task() -> None:
    # A sweep that outlasts the next one's start must not judge the same pilots twice.
    if not cache.add(BROADCAST_SWEEP_LOCK_KEY, True, timeout=SCAN_LOCK_TIMEOUT):
        return
    try:
        sweep_broadcast_ab_tests(timezone.now())
    finally:
        cache.delete(BROADCAST_SWEEP_LOCK_KEY)


@shared_task(**EMAIL_TASK_KWARGS)
@with_team_scope()
def notify_workflow_ab_test_shipped(
    team_id: int, hog_flow_id: str, experiment_id: int, variant: str, holdout: bool = False, refused: bool = False
) -> None:
    """Tell the workflow's creator, in the app and by email, that its A/B test shipped a winner, or found one it couldn't ship."""
    flow = HogFlow.objects.select_related("created_by", "team").filter(team_id=team_id, id=hog_flow_id).first()
    creator = flow.created_by if flow else None
    if flow is None or creator is None or not creator.is_active:
        return
    # The access control filter below passes someone who left the organization or lost the project.
    if not user_can_access_team(creator, flow.team):
        return
    if not RecipientsResolver().filter_by_access_control([creator.id], "hog_flow", flow.team):
        return
    workflow_name = sanitize_display_name(
        flow.name or "", fallback="your workflow", context={"helper": "workflow_ab_test", "field": "name"}
    )
    path = f"/project/{team_id}/workflows/{flow.id}/workflow"
    kind, to_ship = ("refused", " to ship") if refused else ("shipped", "")
    winner = "Control" if variant == "control" else "Holdout" if holdout else "Challenger"
    note = (
        "The holdout sends nothing, so new people no longer get this branch's messages." if winner == "Holdout" else ""
    )
    try:
        create_notification(
            NotificationData(
                team_id=team_id,
                notification_type=NotificationType.EXPERIMENT_CONCLUDED,
                title=f"A/B test in {workflow_name} has a winner{to_ship}"[:100],
                body=f"{winner} won, but it couldn't ship automatically. Ship it from the experiment."
                if refused
                else f"{winner} won. New people now get it. {note}".strip(),
                target_type=TargetType.USER,
                target_id=str(creator.id),
                resource_type="hog_flow",
                resource_id=str(flow.id),
                source_url=path,
                idempotency_key=f"workflow_ab_test_{kind}:{experiment_id}",
            )
        )
    except Exception:
        logger.exception("workflow_ab_test_notification_failed", hog_flow_id=hog_flow_id)
    if not is_email_available(with_absolute_urls=True):
        return
    # sanitize_email_string also HTML-escapes, and the template escapes once, so undo that step only.
    name = html.unescape(sanitize_email_string(workflow_name))
    message = EmailMessage(
        campaign_key=f"workflow_ab_test_{kind}_{experiment_id}",
        template_name="workflow_ab_test_shipped",
        subject=f"Your A/B test in {name} has a winner{to_ship}",
        template_context={
            "workflow_name": name,
            "variant": winner,
            "note": note,
            "refused": refused,
            "workflow_path": path,
            **get_email_team_and_org_context(team=flow.team),
        },
    )
    message.add_user_recipient(creator)
    message.send(send_async=True)
