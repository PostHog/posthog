from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.utils import timezone

import structlog
from celery import shared_task
from temporalio.exceptions import WorkflowAlreadyStartedError

from posthog.exceptions_capture import capture_exception
from posthog.models.agent_registration import AgentRegistration
from posthog.models.organization import Organization
from posthog.temporal.delete_teams.dispatch import start_delete_organization_workflow

logger = structlog.get_logger(__name__)

# The deletion workflow takes the ID of the user who asked for the deletion, and each of its steps
# accepts an ID that matches no user. An unclaimed organization has no user, so expiry passes 0.
NO_REQUESTING_USER_ID = 0


@shared_task(ignore_result=True, soft_time_limit=300, time_limit=360)
def delete_expired_agent_registrations() -> None:
    """Delete each organization that an agent registered and nobody claimed before it expired."""
    if settings.DISABLE_BULK_DELETES:
        return
    expired_registration_ids = list(
        AgentRegistration.objects.unscoped()
        .filter(
            status=AgentRegistration.Status.UNCLAIMED,
            expires_at__lte=timezone.now(),
            organization__is_pending_deletion=False,
        )
        .order_by("expires_at")
        # The task runs hourly, so a batch the size of the hourly registration limit keeps deletion in step with
        # creation.
        .values_list("id", flat=True)[: settings.AGENT_REGISTRATION_GLOBAL_HOURLY_LIMIT]
    )
    for registration_id in expired_registration_ids:
        _start_deletion(registration_id)


def _start_deletion(registration_id: UUID) -> None:
    with transaction.atomic():
        # A claim holds this row lock while it checks the expiry, so a claim and a deletion can't both go ahead.
        registration = (
            AgentRegistration.objects.unscoped()
            .select_for_update(skip_locked=True)
            .filter(id=registration_id, status=AgentRegistration.Status.UNCLAIMED, expires_at__lte=timezone.now())
            .first()
        )
        if registration is None or registration.organization_id is None:
            return
        organization_id = registration.organization_id
        # One update claims the organization, so two overlapping runs start one workflow.
        if not Organization.objects.filter(pk=organization_id, is_pending_deletion=False).update(
            is_pending_deletion=True
        ):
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
    except Exception as e:
        capture_exception(e, additional_properties={"organization_id": str(organization_id)})
        # The workflow did not start, so the next run tries again.
        Organization.objects.filter(pk=organization_id).update(is_pending_deletion=False)
        return
    logger.info("agent_registration_expired", organization_id=str(organization_id))
