from datetime import timedelta
from math import ceil
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from posthog.constants import INTERNAL_BOT_EMAIL_SUFFIX
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.user import User
from posthog.ph_client import get_feature_flag_or_none
from posthog.utils import flag_identity

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.growth.backend.models import SupportBookingPopupImpression


def support_booking_retry_after(organization: Organization) -> int:
    impression = SupportBookingPopupImpression.objects.filter(organization=organization, shown_at__isnull=True).first()
    if not impression or not impression.reserved_until:
        return 0
    return max(0, ceil((impression.reserved_until - timezone.now()).total_seconds()))


def claim_support_booking_popup(user: User, organization: Organization, reservation_id: UUID, shown: bool) -> bool:
    existing = SupportBookingPopupImpression.objects.filter(organization=organization).first()
    if existing and existing.shown_at:
        return shown and existing.reservation_id == reservation_id

    if shown:
        return bool(
            SupportBookingPopupImpression.objects.filter(
                organization=organization,
                reservation_id=reservation_id,
                shown_at__isnull=True,
                reserved_until__gt=timezone.now(),
            ).update(shown_at=timezone.now())
        )

    team = user.current_team if user.current_organization_id == organization.id else None
    member_count = (
        OrganizationMembership.objects.exclude(user__email__endswith=INTERNAL_BOT_EMAIL_SUFFIX)
        .filter(user__is_active=True, organization=organization)
        .count()
    )
    visible_projects = authorization.list_objects(
        resource=Resource(type=ResourceType.PROJECT, organization_id=organization.id),
        action=Action.VIEW,
        subject=Subject(user_id=user.pk),
    )
    if not visible_projects.complete:
        return False
    teams = organization.teams.all()
    if visible_projects.excluded:
        teams = teams.exclude(id__in=visible_projects.ids)
    else:
        teams = teams.filter(id__in=visible_projects.ids)
    project_count = teams.count()
    identity = flag_identity(user, team, organization, member_count=member_count, project_count=project_count)
    if identity is None or (team is not None and team.is_demo):
        return False

    enabled = get_feature_flag_or_none(
        "onboarding-booking-call-popup-enabled",
        identity.distinct_id,
        groups=identity.groups,
        person_properties=identity.person_properties,
        group_properties=identity.group_properties,
        send_feature_flag_events=False,
    )
    if enabled is not True:
        return False

    now = timezone.now()
    with transaction.atomic():
        impression, _ = SupportBookingPopupImpression.objects.select_for_update().get_or_create(
            organization=organization
        )
        if impression.shown_at or (
            impression.reservation_id != reservation_id
            and impression.reserved_until
            and impression.reserved_until > now
        ):
            return False
        impression.reservation_id = reservation_id
        impression.reserved_until = now + timedelta(minutes=1)
        impression.save(update_fields=["reservation_id", "reserved_until"])
    return True
