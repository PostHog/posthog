from datetime import datetime, timedelta
from uuid import UUID

from django.utils import timezone

import posthoganalytics

from posthog.api.oauth.mcp_resource_scopes import is_trusted_posthog_mcp_resource
from posthog.exceptions_capture import capture_exception
from posthog.models.team.team import Team
from posthog.models.user import OnboardingSkippedReason, User

OAUTH_CONNECT_SETUP_STEP_FLAG = "oauth-connect-setup-step"
OAUTH_CONNECT_SETUP_STEP_VARIANTS = frozenset({"control", "test"})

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


def _connect_setup_step_variant(user: User, *, resource: str | None, client_name: str) -> str | None:
    if not is_setup_step_candidate(
        connects_posthog_mcp=resource is not None and is_trusted_posthog_mcp_resource(resource),
        onboarding_skipped_reason=user.onboarding_skipped_reason,
        signup_organization_id=user.onboarding_skipped_organization_id,
        current_organization_id=user.current_organization_id,
        date_joined=user.date_joined,
        now=timezone.now(),
    ):
        return None
    # A person invited into an organization that already sends events has nothing to set up.
    if Team.objects.filter(organization_id=user.current_organization_id, ingested_event=True).exists():
        return None

    organization_id = str(user.current_organization_id)
    try:
        variant = posthoganalytics.get_feature_flag(
            OAUTH_CONNECT_SETUP_STEP_FLAG,
            str(user.distinct_id),
            groups={"organization": organization_id},
            group_properties={"organization": {"id": organization_id, "oauth_client_name": client_name}},
        )
    except Exception as error:
        capture_exception(error)
        return None
    return variant if variant in OAUTH_CONNECT_SETUP_STEP_VARIANTS else None


def connect_setup_step_context(user: User, *, resource: str | None, client_name: str) -> dict[str, dict[str, str]]:
    variant = _connect_setup_step_variant(user, resource=resource, client_name=client_name)
    return {} if variant is None else {"oauth_connect_setup_step": {"variant": variant}}
