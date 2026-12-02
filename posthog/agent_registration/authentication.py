import re
from typing import ClassVar, Optional, Union

from django.http import HttpRequest
from django.utils import timezone

from rest_framework import authentication
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.request import Request

from posthog.agent_registration import tokens
from posthog.agent_registration.availability import registration_enabled
from posthog.models.activity_logging.utils import ActivityCredentialMixin, DeclaredCredentialType
from posthog.models.agent_registration import AgentRegistration
from posthog.synthetic_user import SyntheticUser


class AgentRegistrationPrincipal(SyntheticUser):
    """The agent that registered an unclaimed project. It has no user, because the project has no members."""

    def __init__(self, registration: AgentRegistration, scopes: list[str]) -> None:
        super().__init__(registration.team, distinct_id=registration.registration_id)
        self.registration = registration
        self.scopes = scopes


class AgentRegistrationAuthentication(ActivityCredentialMixin, authentication.BaseAuthentication):
    """Authenticates the short-lived access token an agent gets for an unclaimed project.

    Only the pre-claim API lists this class, so the token works nowhere else. Every request checks that the
    project is still unclaimed, which revokes all pre-claim tokens once a person claims it.
    """

    keyword = "Bearer"
    activity_credential_type: ClassVar[DeclaredCredentialType] = "agent_registration"

    registration: AgentRegistration
    scopes: list[str]

    def authenticate(self, request: Union[HttpRequest, Request]) -> Optional[tuple[AgentRegistrationPrincipal, None]]:
        match = re.match(r"^Bearer\s+(\S+)$", request.headers.get("authorization", ""))
        token = match.group(1) if match else None
        if not token or not tokens.is_pre_claim_access_token(token):
            return None
        if not registration_enabled():
            raise AuthenticationFailed("Anonymous agent registrations are turned off on this server.")
        try:
            claims = tokens.read_pre_claim_access_token(token)
        except tokens.RegistrationTokenError as e:
            raise AuthenticationFailed(f"{e}. Exchange the identity assertion for a new access token.")

        registration = (
            # nosemgrep: idor-lookup-without-team (the ID comes from a token this server signed for one registration)
            AgentRegistration.objects.unscoped()
            .select_related("team")
            .filter(id=claims.registration_id, status=AgentRegistration.Status.UNCLAIMED)
            .first()
        )
        if registration is None or registration.expires_at <= timezone.now():
            raise AuthenticationFailed(
                "This project was claimed or has expired. Use the token the claim returned, or register again."
            )

        self.registration = registration
        self.scopes = claims.scopes
        self.record_activity_actor(None, registration.registration_id)
        return AgentRegistrationPrincipal(registration, claims.scopes), None

    def authenticate_header(self, request: Union[HttpRequest, Request]) -> str:
        return self.keyword
