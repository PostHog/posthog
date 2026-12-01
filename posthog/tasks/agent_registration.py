from uuid import UUID

from django.conf import settings
from django.utils import timezone

import structlog
from celery import shared_task
from temporalio.exceptions import WorkflowAlreadyStartedError

from posthog.models.agent_registration import AgentRegistration
from posthog.models.organization import Organization
from posthog.temporal.delete_teams.dispatch import start_delete_organization_workflow

logger = structlog.get_logger(__name__)

# The deletion workflow takes the ID of the user who asked for the deletion, and each of its steps
# accepts an ID that matches no user. An unclaimed organization has no user, so expiry passes 0.
NO_REQUESTING_USER_ID = 0
EXPIRY_BATCH_SIZE = 100


@shared_task(ignore_result=True, soft_time_limit=300, time_limit=360)
def delete_expired_agent_registrations() -> None:
    """Delete each organization that an agent registered and nobody claimed before it expired.

    A claim is refused once a registration expires, so a registration this task picks can't be claimed while
    its deletion starts.
    """
    if settings.DISABLE_BULK_DELETES:
        return
    expired_organization_ids = list(
        AgentRegistration.objects.unscoped()
        .filter(
            status=AgentRegistration.Status.UNCLAIMED,
            expires_at__lte=timezone.now(),
            organization_id__isnull=False,
        )
        .order_by("expires_at")
        .values_list("organization_id", flat=True)[:EXPIRY_BATCH_SIZE]
    )
    for organization_id in expired_organization_ids:
        _start_organization_deletion(organization_id)


def _start_organization_deletion(organization_id: UUID) -> None:
    # Claim the organization in one update, so two overlapping runs start one workflow.
    claimed = Organization.objects.filter(pk=organization_id, is_pending_deletion=False).update(
        is_pending_deletion=True
    )
    if not claimed:
        return
    organization = Organization.objects.get(pk=organization_id)
    teams = list(organization.teams.only("id", "name"))
    try:
        start_delete_organization_workflow(
            team_ids=[team.pk for team in teams],
            organization_id=str(organization_id),
            user_id=NO_REQUESTING_USER_ID,
            organization_name=organization.name,
            project_names=[team.name for team in teams],
        )
    except WorkflowAlreadyStartedError:
        return
    except Exception:
        logger.exception("agent_registration_expiry_dispatch_failed", organization_id=str(organization_id))
        # The workflow did not start, so the next run tries again.
        Organization.objects.filter(pk=organization_id).update(is_pending_deletion=False)
        return
    logger.info("agent_registration_expired", organization_id=str(organization_id))
