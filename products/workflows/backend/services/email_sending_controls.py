"""Staff controls over a team's workflow email sending: suspension and the pinned trust tier."""

from django.db import transaction
from django.utils import timezone

from posthog.models.team import Team
from posthog.models.team.extensions import get_or_create_team_extension

from products.workflows.backend.facade.contracts import EmailSendingState, EmailSendingSuspensionChange
from products.workflows.backend.models.team_workflows_config import TeamWorkflowsConfig
from products.workflows.backend.services.email_sending_tier_audit import log_email_sending_tier_change
from products.workflows.backend.utils.email_sending_tiers import MIN_EMAIL_SENDING_TIER


def ensure_workflows_config(team_id: int) -> Team:
    team = Team.objects.get(pk=team_id)
    get_or_create_team_extension(team, TeamWorkflowsConfig)
    return team


def get_email_sending_state(team_id: int) -> EmailSendingState | None:
    config = TeamWorkflowsConfig.objects.filter(team_id=team_id).first()
    if config is None:
        return None
    return EmailSendingState(
        suspended_at=config.email_sending_suspended_at,
        suspension_reason=config.email_sending_suspension_reason,
        tier=config.email_sending_tier,
        tier_pinned=config.email_sending_tier_pinned,
        tier_updated_at=config.email_sending_tier_updated_at,
        provider_paused=config.ses_tenant_sending_status.strip().upper() == "DISABLED",
        provider_reputation_impact=config.ses_tenant_reputation_impact.strip().upper(),
    )


def suspend_email_sending(
    team_id: int, reason: str, *, user_id: int | None = None, was_impersonated: bool = False
) -> EmailSendingSuspensionChange:
    team = ensure_workflows_config(team_id)
    with transaction.atomic():
        config = TeamWorkflowsConfig.objects.select_for_update().get(team_id=team_id)
        if config.email_sending_suspended_at is not None:
            return EmailSendingSuspensionChange(
                changed_at=None, previously_suspended_at=config.email_sending_suspended_at
            )
        previous_tier = config.email_sending_tier
        pinned = config.email_sending_tier_pinned
        suspended_at = timezone.now()
        config.email_sending_suspended_at = suspended_at
        config.email_sending_suspension_reason = reason
        config.email_sending_tier = MIN_EMAIL_SENDING_TIER
        config.email_sending_tier_updated_at = suspended_at
        config.email_sending_tier_demoted_at = suspended_at
        config.save(
            update_fields=[
                "email_sending_suspended_at",
                "email_sending_suspension_reason",
                "email_sending_tier",
                "email_sending_tier_updated_at",
                "email_sending_tier_demoted_at",
            ]
        )
    log_email_sending_tier_change(
        team,
        previous_tier=previous_tier,
        new_tier=MIN_EMAIL_SENDING_TIER,
        reason="staff_suspension",
        pin_change=(pinned, pinned),
        user_id=user_id,
        was_impersonated=was_impersonated,
    )
    return EmailSendingSuspensionChange(changed_at=suspended_at)


def unsuspend_email_sending(team_id: int) -> EmailSendingSuspensionChange:
    with transaction.atomic():
        config = TeamWorkflowsConfig.objects.select_for_update().filter(team_id=team_id).first()
        if not config or config.email_sending_suspended_at is None:
            return EmailSendingSuspensionChange(changed_at=None)
        unsuspended_at = timezone.now()
        config.email_sending_suspended_at = None
        config.email_sending_suspension_reason = ""
        config.save(update_fields=["email_sending_suspended_at", "email_sending_suspension_reason"])
    return EmailSendingSuspensionChange(changed_at=unsuspended_at)


def set_email_sending_tier(
    team_id: int, *, tier: int, pinned: bool, user_id: int | None = None, was_impersonated: bool = False
) -> int:
    """Write a staff-chosen tier and pin state, and return the tier the team had before."""
    team = ensure_workflows_config(team_id)
    with transaction.atomic():
        config = TeamWorkflowsConfig.objects.select_for_update().get(team_id=team_id)
        previous_tier = config.email_sending_tier
        previous_pinned = config.email_sending_tier_pinned
        config.email_sending_tier = tier
        config.email_sending_tier_pinned = pinned
        if tier != previous_tier:
            config.email_sending_tier_updated_at = timezone.now()
        config.save(
            update_fields=[
                "email_sending_tier",
                "email_sending_tier_pinned",
                "email_sending_tier_updated_at",
            ]
        )
    log_email_sending_tier_change(
        team,
        previous_tier=previous_tier,
        new_tier=tier,
        reason="staff_set",
        pin_change=(previous_pinned, pinned),
        user_id=user_id,
        was_impersonated=was_impersonated,
    )
    return previous_tier
