"""The auth.md `anonymous` identity type: register, exchange, claim.

An agent registers with no account. PostHog creates an organization and a project that have no members,
and returns an identity assertion and a claim token. The agent exchanges the assertion for short-lived
access tokens that work only on the pre-claim API. A person claims the project in the browser with a code
the agent shows them, and becomes its owner. The agent then gets ordinary OAuth access tokens that act as
that person, limited to the claimed project.
"""

from dataclasses import field
from datetime import datetime, timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

import structlog
import posthoganalytics
from oauth2_provider.models import AbstractApplication
from rest_framework import status

from posthog.agent_registration import tokens
from posthog.agent_registration.capabilities import POST_CLAIM_SCOPES, PRE_CLAIM_SCOPES, unclaimed_usage
from posthog.dataclasses import frozen
from posthog.event_usage import report_user_joined_organization
from posthog.models.agent_registration import AgentRegistration
from posthog.models.oauth import OAuthAccessToken, OAuthApplication, mint_oauth_access_token
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.user import User

logger = structlog.get_logger(__name__)

AGENT_REGISTRATION_CLIENT_ID = "posthog-agent-registration"
MAX_USER_CODE_FAILURES = 5
CLAIM_POLL_INTERVAL_SECONDS = 5
MAX_CLAIM_POLL_INTERVAL_SECONDS = 60
# A poll this much earlier than the interval still counts as on time, so network jitter doesn't earn a slow_down.
POLL_INTERVAL_TOLERANCE = timedelta(seconds=1)
POST_CLAIM_ACCESS_TOKEN_LIFETIME = timedelta(hours=1)


class AgentAuthError(Exception):
    def __init__(self, error: str, description: str, http_status: int = status.HTTP_400_BAD_REQUEST) -> None:
        super().__init__(description)
        self.error = error
        self.description = description
        self.http_status = http_status

    def body(self) -> dict[str, str]:
        return {"error": self.error, "error_description": self.description}


@frozen
class NewRegistration:
    registration: AgentRegistration
    identity_assertion: tokens.IdentityAssertion
    claim_token: str = field(repr=False)


@frozen
class IssuedToken:
    access_token: str = field(repr=False)
    scopes: list[str]
    expires_in_seconds: int


@frozen
class ClaimAttempt:
    registration: AgentRegistration
    attempt_token: str = field(repr=False)
    user_code: str = field(repr=False)
    expires_at: datetime


@frozen
class ClaimedTokens:
    access_token: IssuedToken
    identity_assertion: tokens.IdentityAssertion


def registration_enabled() -> bool:
    return settings.AGENT_ANONYMOUS_REGISTRATION_ENABLED and tokens.signing_configured()


def _require_enabled() -> None:
    if not registration_enabled():
        raise AgentAuthError(
            "unsupported_identity_type",
            "This server doesn't accept anonymous agent registrations.",
        )


def register_anonymous() -> NewRegistration:
    _require_enabled()
    now = timezone.now()
    expires_at = now + timedelta(seconds=settings.AGENT_REGISTRATION_TTL_SECONDS)
    claim_token = tokens.new_claim_token()
    with transaction.atomic():
        organization, _, team = Organization.objects.bootstrap(
            None, name="Agent project", usage=unclaimed_usage(now, expires_at)
        )
        registration = AgentRegistration.objects.for_team(team.id, canonical=True).create(
            team=team,
            organization=organization,
            expires_at=expires_at,
            claim_token_hash=tokens.hash_secret(claim_token),
        )
    logger.info("agent_registration_created", registration_id=registration.registration_id, team_id=team.id)
    posthoganalytics.capture(
        distinct_id=registration.registration_id,
        event="agent registration created",
        properties={"$process_person_profile": False, "team_id": team.id},
        groups={"organization": str(organization.id)},
    )
    return NewRegistration(
        registration=registration,
        identity_assertion=tokens.mint_identity_assertion(registration, expires_at),
        claim_token=claim_token,
    )


def _invalid_grant(description: str) -> AgentAuthError:
    return AgentAuthError("invalid_grant", description)


def _granted_scopes(available: tuple[str, ...], requested_scope: str | None) -> list[str]:
    if requested_scope is None:
        return list(available)
    requested = set(requested_scope.split())
    return [scope for scope in available if scope in requested]


def _is_claimer_still_member(registration: AgentRegistration) -> bool:
    return (
        registration.claimed_by_id is not None
        and OrganizationMembership.objects.filter(
            organization_id=registration.organization_id,
            user_id=registration.claimed_by_id,
            user__is_active=True,
        ).exists()
    )


def agent_registration_application() -> OAuthApplication:
    """The application every post-claim access token belongs to, because the OAuth authenticator refuses a
    token without one. It has no redirect URI and is not verified, so no client can run an OAuth flow with it."""
    application, _ = OAuthApplication.objects.get_or_create(
        client_id=AGENT_REGISTRATION_CLIENT_ID,
        defaults={
            "name": "Agent that created this project",
            "client_type": AbstractApplication.CLIENT_PUBLIC,
            "authorization_grant_type": AbstractApplication.GRANT_DEVICE_CODE,
            "redirect_uris": "",
            "algorithm": AbstractApplication.RS256_ALGORITHM,
            "skip_authorization": False,
        },
    )
    return application


def _mint_post_claim_access_token(registration: AgentRegistration, scopes: list[str]) -> IssuedToken:
    claimer = registration.claimed_by
    if claimer is None:
        raise _invalid_grant("This registration has no owner.")
    access_token: OAuthAccessToken = mint_oauth_access_token(
        application=agent_registration_application(),
        user=claimer,
        scope=" ".join(scopes),
        lifetime=POST_CLAIM_ACCESS_TOKEN_LIFETIME,
        scoped_teams=[registration.team_id],
    )
    return IssuedToken(
        access_token=access_token.token,
        scopes=scopes,
        expires_in_seconds=int(POST_CLAIM_ACCESS_TOKEN_LIFETIME.total_seconds()),
    )


def exchange_identity_assertion(assertion: str, requested_scope: str | None) -> IssuedToken:
    """The jwt-bearer grant for an assertion this deployment issued. There is no refresh token: the agent
    exchanges the assertion again."""
    _require_enabled()
    try:
        claims = tokens.read_identity_assertion(assertion)
    except tokens.RegistrationTokenError as e:
        raise _invalid_grant(f"The identity assertion is not valid: {e}. Register again.")

    registration = (
        AgentRegistration.objects.unscoped().select_related("claimed_by").filter(id=claims.registration_id).first()
    )
    if registration is None or claims.version != registration.assertion_version:
        raise _invalid_grant("The identity assertion was replaced or its project was deleted. Register again.")

    if registration.status == AgentRegistration.Status.UNCLAIMED:
        if registration.expires_at <= timezone.now():
            raise _invalid_grant("The unclaimed project expired. Register again.")
        pre_claim = tokens.mint_pre_claim_access_token(registration, _granted_scopes(PRE_CLAIM_SCOPES, requested_scope))
        return IssuedToken(
            access_token=pre_claim.token, scopes=pre_claim.scopes, expires_in_seconds=pre_claim.expires_in_seconds
        )

    if not _is_claimer_still_member(registration):
        raise _invalid_grant("The person who claimed this project no longer has access to it.")
    return _mint_post_claim_access_token(registration, _granted_scopes(POST_CLAIM_SCOPES, requested_scope))


def _registration_for_claim_token(claim_token: str, *, lock: bool = False) -> AgentRegistration | None:
    if not claim_token.startswith(tokens.CLAIM_TOKEN_PREFIX):
        return None
    queryset = AgentRegistration.objects.unscoped().filter(claim_token_hash=tokens.hash_secret(claim_token))
    if lock:
        queryset = queryset.select_for_update()
    return queryset.first()


def start_claim(claim_token: str, email: str | None) -> ClaimAttempt:
    """Each call starts a new attempt with a new code, and the previous claim link stops working."""
    _require_enabled()
    attempt_token = tokens.new_claim_attempt_token()
    user_code = tokens.new_user_code()
    now = timezone.now()
    expires_at = now + timedelta(seconds=settings.AGENT_REGISTRATION_CLAIM_ATTEMPT_TTL_SECONDS)
    with transaction.atomic():
        registration = _registration_for_claim_token(claim_token, lock=True)
        if registration is None:
            raise AgentAuthError("invalid_claim_token", "The claim token is not valid.", status.HTTP_404_NOT_FOUND)
        if registration.status != AgentRegistration.Status.UNCLAIMED:
            raise AgentAuthError("claimed_or_in_flight", "This project was already claimed.", status.HTTP_409_CONFLICT)
        if registration.expires_at <= now:
            raise AgentAuthError(
                "claim_expired", "The unclaimed project expired. Register again.", status.HTTP_410_GONE
            )
        registration.claim_attempt_token_hash = tokens.hash_secret(attempt_token)
        registration.claim_user_code_hash = tokens.hash_secret(user_code)
        registration.claim_email = email or None
        registration.claim_attempt_expires_at = min(expires_at, registration.expires_at)
        registration.claim_attempt_failures = 0
        registration.claim_last_polled_at = None
        registration.claim_poll_interval_seconds = CLAIM_POLL_INTERVAL_SECONDS
        registration.save()
    return ClaimAttempt(
        registration=registration,
        attempt_token=attempt_token,
        user_code=user_code,
        expires_at=registration.claim_attempt_expires_at,
    )


def claim_verification_uri(attempt_token: str) -> str:
    return f"{settings.SITE_URL.rstrip('/')}/agent/claim?claim_attempt_token={attempt_token}"


def registration_for_claim_attempt(attempt_token: str) -> AgentRegistration | None:
    if not attempt_token:
        return None
    return (
        AgentRegistration.objects.unscoped()
        .select_related("organization", "team")
        .filter(
            claim_attempt_token_hash=tokens.hash_secret(attempt_token),
            status=AgentRegistration.Status.UNCLAIMED,
            claim_attempt_expires_at__gt=timezone.now(),
            claim_attempt_failures__lt=MAX_USER_CODE_FAILURES,
        )
        .first()
    )


def _invalid_claim_attempt() -> AgentAuthError:
    return AgentAuthError("invalid_claim_attempt", "This claim link is no longer valid. Ask the agent for a new one.")


def _claim_refusal(registration: AgentRegistration, user_code: str, user: User) -> AgentAuthError | None:
    if registration.status != AgentRegistration.Status.UNCLAIMED:
        return _invalid_claim_attempt()
    now = timezone.now()
    if registration.expires_at <= now or (registration.claim_attempt_expires_at or now) <= now:
        return AgentAuthError("claim_expired", "This claim link expired. Ask the agent for a new one.")
    if registration.claim_attempt_failures >= MAX_USER_CODE_FAILURES:
        return AgentAuthError(
            "invalid_claim_attempt", "Too many wrong codes for this claim link. Ask the agent for a new one."
        )
    if not tokens.secret_matches(user_code.strip(), registration.claim_user_code_hash):
        return AgentAuthError("invalid_user_code", "The code doesn't match. Check the code the agent gave you.")
    if registration.claim_email and registration.claim_email.lower() != user.email.lower():
        return AgentAuthError(
            "email_mismatch",
            f"The agent asked for this project to be claimed by {registration.claim_email}. Log in with that account.",
        )
    return None


def approve_claim(attempt_token: str, user_code: str, user: User) -> AgentRegistration:
    """Make `user` the owner of the registration's organization. Raises AgentAuthError when the claim is refused."""
    _require_enabled()
    with transaction.atomic():
        registration = (
            AgentRegistration.objects.unscoped()
            .select_for_update()
            .filter(claim_attempt_token_hash=tokens.hash_secret(attempt_token))
            .first()
        )
        if registration is None:
            raise _invalid_claim_attempt()
        refusal = _claim_refusal(registration, user_code, user)
        if refusal is None:
            _transfer_ownership(registration, user)
            transaction.on_commit(lambda: _report_claim(registration, user))
            return registration
        if refusal.error == "invalid_user_code":
            registration.claim_attempt_failures += 1
            registration.save(update_fields=["claim_attempt_failures"])
    # The failure count must commit, so the refusal is raised after the transaction instead of inside it.
    raise refusal


def _transfer_ownership(registration: AgentRegistration, user: User) -> None:
    organization = Organization.objects.get(pk=registration.organization_id)
    # The organization gets the limits of any new organization: billing fills `usage` in, and the next quota
    # run lifts the unclaimed limits from its project tokens.
    organization.usage = None
    organization.save(update_fields=["usage"])
    user.join(organization=organization, level=OrganizationMembership.Level.OWNER)
    user.current_team_id = registration.team_id
    user.save(update_fields=["current_organization", "current_team"])
    registration.status = AgentRegistration.Status.CLAIMED
    registration.claimed_by = user
    registration.claimed_at = timezone.now()
    # Revokes the pre-claim identity assertion. Pre-claim access tokens stop working because the
    # registration is no longer unclaimed.
    registration.assertion_version += 1
    registration.claim_attempt_token_hash = None
    registration.claim_user_code_hash = None
    registration.claim_email = None
    registration.save()


def _report_claim(registration: AgentRegistration, user: User) -> None:
    organization = Organization.objects.get(pk=registration.organization_id)
    report_user_joined_organization(organization, user)
    posthoganalytics.capture(
        distinct_id=user.distinct_id,
        event="agent registration claimed",
        properties={
            "registration_age_seconds": int(
                ((registration.claimed_at or timezone.now()) - registration.created_at).total_seconds()
            ),
            "claimed_by_new_user": user.date_joined >= registration.created_at,
            "team_id": registration.team_id,
        },
        groups={"organization": str(organization.id)},
    )


def poll_claim(claim_token: str) -> ClaimedTokens:
    """The claim grant at the token endpoint. Raises AgentAuthError with `authorization_pending` until a person
    claims the project, like the RFC 8628 device grant."""
    _require_enabled()
    now = timezone.now()
    with transaction.atomic():
        registration = _registration_for_claim_token(claim_token, lock=True)
        if registration is None:
            raise _invalid_grant("The claim token is not valid.")

        if registration.status == AgentRegistration.Status.UNCLAIMED:
            attempt_expires_at = registration.claim_attempt_expires_at
            if attempt_expires_at is None or attempt_expires_at <= now or registration.expires_at <= now:
                raise AgentAuthError(
                    "expired_token", "No claim is in progress. Start one at the claim endpoint and show the new code."
                )
            last_polled_at = registration.claim_last_polled_at
            interval = timedelta(seconds=registration.claim_poll_interval_seconds)
            registration.claim_last_polled_at = now
            if last_polled_at is not None and now - last_polled_at < interval - POLL_INTERVAL_TOLERANCE:
                registration.claim_poll_interval_seconds = min(
                    registration.claim_poll_interval_seconds + CLAIM_POLL_INTERVAL_SECONDS,
                    MAX_CLAIM_POLL_INTERVAL_SECONDS,
                )
                registration.save(update_fields=["claim_last_polled_at", "claim_poll_interval_seconds"])
                error = AgentAuthError("slow_down", "Poll less often.")
            else:
                registration.save(update_fields=["claim_last_polled_at"])
                error = AgentAuthError("authorization_pending", "The person hasn't claimed the project yet.")
        else:
            claimed_at = registration.claimed_at or now
            delivery_window = timedelta(seconds=settings.AGENT_REGISTRATION_CLAIM_ATTEMPT_TTL_SECONDS)
            if now - claimed_at > delivery_window:
                raise _invalid_grant("The claim finished earlier. Exchange the identity assertion it returned.")
            if not _is_claimer_still_member(registration):
                raise _invalid_grant("The person who claimed this project no longer has access to it.")
            # Each delivery replaces the previous post-claim assertion, so only the latest poller's copy works.
            registration.assertion_version += 1
            registration.save(update_fields=["assertion_version"])
            assertion = tokens.mint_identity_assertion(
                registration,
                claimed_at + timedelta(seconds=settings.AGENT_REGISTRATION_CLAIMED_ASSERTION_TTL_SECONDS),
            )
            return ClaimedTokens(
                access_token=_mint_post_claim_access_token(registration, list(POST_CLAIM_SCOPES)),
                identity_assertion=assertion,
            )
    raise error
