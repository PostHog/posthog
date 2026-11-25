from collections.abc import Sequence
from datetime import datetime
from uuid import UUID, uuid4

from django.db import transaction
from django.db.models import QuerySet

from rest_framework.exceptions import ValidationError

from posthog.accessible_teams import AccessibleTeams, CredentialScopeDenied
from posthog.models import Organization, OrganizationMembership, PersonalAPIKey, Team, User
from posthog.models.personal_api_key import max_personal_api_keys_for_user
from posthog.models.user import UserType
from posthog.models.utils import strict_fetch
from posthog.personal_api_key_minting import MintedPersonalAPIKey, mint_personal_api_key
from posthog.service_accounts.emails import generated_service_account_email


def service_accounts(organization: Organization) -> QuerySet[OrganizationMembership]:
    return strict_fetch(
        OrganizationMembership.objects.filter(organization=organization, user__type=UserType.SERVICE_ACCOUNT)
        .select_related("user", "organization")
        .order_by("-joined_at", "id")
    )


def create_service_account(organization: Organization, *, name: str) -> OrganizationMembership:
    with transaction.atomic():
        user_uuid = uuid4()
        user = User.objects.create_user(
            email=generated_service_account_email(user_uuid),
            password=None,
            first_name=name,
            uuid=user_uuid,
            type=UserType.SERVICE_ACCOUNT,
            allow_impersonation=False,
            current_organization=organization,
        )
        user.set_unusable_password()
        user.save(update_fields=["password"])
        return OrganizationMembership.objects.create(
            user=user, organization=organization, level=OrganizationMembership.Level.MEMBER
        )


def rename_service_account(membership: OrganizationMembership, *, name: str) -> OrganizationMembership:
    membership.user.first_name = name
    membership.user.save(update_fields=["first_name"])
    return membership


def api_keys(membership: OrganizationMembership) -> QuerySet[PersonalAPIKey]:
    # Rolling discloses a secret, so membership alone cannot authorize keys usable in other organizations.
    return PersonalAPIKey.objects.filter(
        user_id=membership.user_id, scoped_organizations=[str(membership.organization_id)]
    )


def api_key_teams(membership: OrganizationMembership, team_ids: Sequence[int]) -> AccessibleTeams:
    """The project restriction for a key of this account. No ids means every project the account can access."""
    owner = membership.user
    if not team_ids:
        return AccessibleTeams.all_for(owner)
    in_organization = Team.objects.filter(organization_id=membership.organization_id, pk__in=team_ids).count()
    if in_organization != len(set(team_ids)):
        raise ValidationError({"scoped_teams": "Select projects in this organization."})
    try:
        return AccessibleTeams.for_user(owner, team_ids)
    except CredentialScopeDenied:
        raise ValidationError({"scoped_teams": "The service account cannot access these projects."}) from None


def create_api_key(
    membership: OrganizationMembership,
    *,
    label: str,
    scopes: Sequence[str],
    team_ids: Sequence[int] = (),
    expires_at: datetime | None = None,
    description: str | None = None,
) -> MintedPersonalAPIKey:
    owner = membership.user
    if not owner.is_active:
        raise ValidationError("Enable this service account before creating an API key.")
    limit = max_personal_api_keys_for_user(owner)
    if PersonalAPIKey.objects.filter(user=owner).count() >= limit:
        raise ValidationError(f"This service account can have at most {limit} API keys.")
    return mint_personal_api_key(
        owner,
        label=label,
        scopes=scopes,
        teams=api_key_teams(membership, team_ids),
        organization_ids=[str(membership.organization_id)],
        expires_at=expires_at,
        description=description,
    )


def set_service_account_active(
    organization: Organization, account_id: UUID, *, is_active: bool
) -> OrganizationMembership:
    with transaction.atomic():
        membership = service_accounts(organization).select_for_update(of=("self", "user")).get(user__uuid=account_id)
        membership.user.is_active = is_active
        membership.user.save(update_fields=["is_active"])
        return membership
