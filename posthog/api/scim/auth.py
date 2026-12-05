import secrets
from dataclasses import dataclass, field
from typing import Optional

from django.contrib.auth.hashers import check_password, make_password
from django.utils.crypto import constant_time_compare

from rest_framework import exceptions
from rest_framework.authentication import BaseAuthentication
from rest_framework.request import Request

from posthog.api.scim.metrics import (
    SCIM_AUTHENTICATION_DURATION_SECONDS,
    SCIM_TOKEN_HASH_DURATION_SECONDS,
    time_scim_phase,
)
from posthog.constants import AvailableFeature
from posthog.ip_restrictions import enforce_ip_restrictions
from posthog.models.activity_logging.utils import ActivityCredentialMixin
from posthog.models.identity_provider_config import IdentityProviderConfig
from posthog.models.utils import hash_key_value


class SCIMAuthToken:
    """
    Wrapper class to make IdentityProviderConfig compatible with DRF's authentication system.
    DRF expects request.user to have is_authenticated property.
    """

    def __init__(self, config: IdentityProviderConfig):
        self.config = config
        self.current_organization_id = config.organization_id
        self.is_authenticated = True
        self.is_active = True
        self.pk = None  # SCIM auth doesn't have a user PK
        self.id = None

    def __str__(self):
        return f"SCIMAuth({self.config.scim_slug})"


class SCIMBearerTokenAuthentication(ActivityCredentialMixin, BaseAuthentication):
    """
    Authenticates against the SCIM bearer token, which identifies the tenant either together with
    the `scim_slug` in the URL (`/scim/v2/{scim_slug}/Users`) or on its own (`/scim/v2/Users`).
    Both URL shapes are supported permanently.
    """

    activity_credential_type = "scim"

    @time_scim_phase(SCIM_AUTHENTICATION_DURATION_SECONDS)
    def authenticate(self, request: Request) -> Optional[tuple[SCIMAuthToken, IdentityProviderConfig]]:
        if not request.path.startswith("/scim/"):
            return None

        auth_header = request.headers.get("authorization", "")
        token = auth_header[7:] if auth_header.startswith("Bearer ") else ""

        if not token:
            raise exceptions.NotAuthenticated("Bearer token required for SCIM endpoints")

        digest = hash_key_value(token)
        # From the matched route, not the path: `/scim/v2/Users/42` also has four segments, and its
        # third is a resource name.
        match = getattr(request, "resolver_match", None)
        config = self._resolve_config(digest, match.kwargs.get("scim_slug") if match else None)

        hashed_token = config.scim_bearer_token
        # SCIM stays gated behind domain verification, which the config API doesn't check. Any of the
        # config's verified domains admits the request — it names a config, not one of the domains
        # behind it — so the config, and its organization, is what scopes the request from here.
        if (
            not config.has_scim
            or not hashed_token
            or not config.organization_domains.filter(verified_at__isnull=False).exists()
        ):
            raise exceptions.AuthenticationFailed("SCIM is not enabled on a verified domain for this configuration")

        if not config.organization.is_feature_available(AvailableFeature.SCIM):
            raise exceptions.AuthenticationFailed("Your organization does not have the required license to use SCIM")

        # Tokens have 256 bits of randomness, so a match on the stored SHA-256 digest is sufficient.
        if not constant_time_compare(config.scim_token_digest or "", digest):
            # Use the salted hash to backfill or repair a missing or stale lookup digest by slug.
            with time_scim_phase(SCIM_TOKEN_HASH_DURATION_SECONDS):
                valid = check_password(token, hashed_token)
            if not valid:
                raise exceptions.AuthenticationFailed("Invalid bearer token")

            # A concurrent token rotation or disable must not restore the old token's digest.
            IdentityProviderConfig.objects.filter(pk=config.pk, scim_bearer_token=hashed_token).update(
                scim_token_digest=digest
            )

        user = SCIMAuthToken(config)
        enforce_ip_restrictions(request, user, self)
        self.record_activity_actor(None, str(config.id))
        return (user, config)

    def _resolve_config(self, digest: str, scim_slug: Optional[str]) -> IdentityProviderConfig:
        """
        Find the tenant's config from the slug in the URL, or, on the slug-free `/scim/v2/*` routes,
        from the bearer token alone.
        """
        configs = IdentityProviderConfig.objects.select_related("organization")

        if scim_slug:
            try:
                # nosemgrep: idor-lookup-without-org (SCIM bearer token auth, config slug is tenant identifier)
                return configs.get(scim_slug=scim_slug)
            except IdentityProviderConfig.DoesNotExist:
                raise exceptions.AuthenticationFailed("Invalid SCIM slug")

        try:
            return configs.get(scim_token_digest=digest)
        except IdentityProviderConfig.DoesNotExist:
            raise exceptions.AuthenticationFailed("Invalid bearer token")


@dataclass(frozen=True)
class ScimToken:
    # `plain` is shown to the user once. Only `hashed` is persisted.
    plain: str = field(repr=False)
    hashed: str


def generate_scim_token() -> ScimToken:
    """Generate a new SCIM bearer token."""
    plain_token = secrets.token_urlsafe(32)
    hashed_token = make_password(plain_token)
    return ScimToken(plain=plain_token, hashed=hashed_token)
