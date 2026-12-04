from posthog.models.organization import Organization
from posthog.models.user import User
from posthog.ph_client import get_feature_flag_or_none
from posthog.utils import flag_identity

from products.growth.backend.models import SupportBookingPopupImpression


def claim_support_booking_popup(user: User, organization: Organization) -> bool:
    if SupportBookingPopupImpression.objects.filter(organization=organization).exists():
        return False

    team = user.current_team if user.current_organization_id == organization.id else None
    identity = flag_identity(user, team, organization)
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

    _, claimed = SupportBookingPopupImpression.objects.get_or_create(organization=organization)
    return claimed
