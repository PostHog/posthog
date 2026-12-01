from datetime import datetime, timedelta
from uuid import UUID

from django.utils import timezone

from posthog.api.oauth.mcp_resource_scopes import is_trusted_posthog_mcp_resource
from posthog.models.team.team import Team
from posthog.models.user import OnboardingSkippedReason, User
from posthog.ph_client import get_feature_flag_or_none
from posthog.utils import flag_identity

OAUTH_CONNECT_SETUP_STEP_FLAG = "oauth-connect-setup-step"

# Long enough for an email verification that takes the rest of the day. A person who signed up
# through a connector before that, and now connects another client, is not a new signup.
NEW_SIGNUP_WINDOW = timedelta(hours=24)


def is_setup_step_candidate(
    *,
    connects_posthog_mcp: bool,
    onboarding_skipped_reason: str | None,
    signup_organization_id: UUID | None,
    current_organization_id: UUID | None,
    date_joined: datetime,
    now: datetime,
) -> bool:
    return (
        connects_posthog_mcp
        and onboarding_skipped_reason == OnboardingSkippedReason.CONNECTOR
        and signup_organization_id is not None
        and signup_organization_id == current_organization_id
        and now - date_joined <= NEW_SIGNUP_WINDOW
    )


def _shows_connect_setup_step(user: User, resource: str | None) -> bool:
    if not is_setup_step_candidate(
        connects_posthog_mcp=resource is not None and is_trusted_posthog_mcp_resource(resource),
        onboarding_skipped_reason=user.onboarding_skipped_reason,
        signup_organization_id=user.onboarding_skipped_organization_id,
        current_organization_id=user.current_organization_id,
        date_joined=user.date_joined,
        now=timezone.now(),
    ):
        return False
    # A person invited into an organization that already sends events has nothing to set up.
    if Team.objects.filter(organization_id=user.current_organization_id, ingested_event=True).exists():
        return False

    identity = flag_identity(user, user.team, user.organization)
    if identity is None:
        return False
    # Evaluating the flag sends the experiment exposure, so it runs only for people in the experiment.
    # Local evaluation keeps the consent page off the network, and a flag it cannot decide shows no step.
    variant = get_feature_flag_or_none(
        OAUTH_CONNECT_SETUP_STEP_FLAG,
        identity.distinct_id,
        groups=identity.groups,
        person_properties=identity.person_properties,
        group_properties=identity.group_properties,
        only_evaluate_locally=True,
    )
    return variant == "test"


def connect_setup_step_context(user: User, *, resource: str | None) -> dict[str, bool]:
    return {"oauth_connect_setup_step": True} if _shows_connect_setup_step(user, resource) else {}
