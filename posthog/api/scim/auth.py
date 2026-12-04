import json
import secrets
from dataclasses import dataclass, field
from typing import Optional
from uuid import UUID

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.core.signing import BadSignature, TimestampSigner
from django.db import router
from django.utils.crypto import constant_time_compare, salted_hmac

from rest_framework import exceptions
from rest_framework.authentication import BaseAuthentication
from rest_framework.request import Request

from posthog.caching.scim_token_verification import SCIM_TOKEN_VERIFICATION_TTL_SECONDS, SCIMTokenVerificationCache
from posthog.constants import AvailableFeature
from posthog.ip_restrictions import enforce_ip_restrictions
from posthog.models.activity_logging.utils import ActivityCredentialMixin
from posthog.models.identity_provider_config import IdentityProviderConfig
from posthog.models.utils import hash_key_value


def _proof_matches(signer: TimestampSigner, proof: str | None, fingerprints: list[str]) -> bool:
    if proof is None or not proof.isascii():
        return False
    try:
        fingerprint = signer.unsign(proof, max_age=SCIM_TOKEN_VERIFICATION_TTL_SECONDS)
    except BadSignature:
        return False
    return any(constant_time_compare(fingerprint, expected) for expected in fingerprints)


def _verify_bearer_token(config_id: UUID, token: str, encoded_token: str, *, digest_matches: bool) -> bool:
    keys = settings.SCIM_TOKEN_CACHE_SIGNING_KEYS
    if not digest_matches or not keys:
        return check_password(token, encoded_token)

    cache = SCIMTokenVerificationCache(config_id, encoded_token)
    signer = TimestampSigner(key=keys[0], salt="posthog.scim.token_verification.proof.v1", fallback_keys=[*keys[1:]])
    # A proof only applies to the supplied token under the current credential and hasher policy.
    credential = json.dumps((str(config_id), token, encoded_token, settings.PASSWORD_HASHERS), separators=(",", ":"))
    fingerprints = [
        salted_hmac(
            "posthog.scim.token_verification.credential.v1", credential, secret=key, algorithm="sha256"
        ).hexdigest()
        for key in keys
    ]
    if _proof_matches(signer, cache.get(), fingerprints):
        return True
    if not check_password(token, encoded_token):
        return False

    cache.set(signer.sign(fingerprints[0]))
    return True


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

    def authenticate(self, request: Request) -> Optional[tuple[SCIMAuthToken, IdentityProviderConfig]]:
        if not request.path.startswith("/scim/"):
            return None

        auth_header = request.headers.get("authorization", "")
        token = auth_header[7:] if auth_header.startswith("Bearer ") else ""

        if not token:
            raise exceptions.NotAuthenticated("Bearer token required for SCIM endpoints")

        # From the matched route, not the path: `/scim/v2/Users/42` also has four segments, and its
        # third is a resource name.
        match = getattr(request, "resolver_match", None)
        config = self._resolve_config(token, match.kwargs.get("scim_slug") if match else None)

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

        # The stored lookup digest can only be established by a fresh password check.
        digest = hash_key_value(token)
        digest_matches = constant_time_compare(config.scim_token_digest or "", digest)
        if not _verify_bearer_token(config.id, token, hashed_token, digest_matches=digest_matches):
            raise exceptions.AuthenticationFailed("Invalid bearer token")

        # Tokens issued before `scim_token_digest` existed can only be resolved by slug (the stored
        # hash is salted, the plaintext shown once), so backfill the digest from this verified request
        # rather than making every customer rotate their token.
        if not digest_matches:
            # A concurrent token rotation or disable must not restore the old token's digest.
            IdentityProviderConfig.objects.filter(pk=config.pk, scim_bearer_token=hashed_token).update(
                scim_token_digest=digest
            )

        user = SCIMAuthToken(config)
        enforce_ip_restrictions(request, user, self)
        self.record_activity_actor(None, str(config.id))
        return (user, config)

    def _resolve_config(self, token: str, scim_slug: Optional[str]) -> IdentityProviderConfig:
        """
        Find the tenant's config from the slug in the URL, or, on the slug-free `/scim/v2/*` routes,
        from the bearer token alone.
        """
        # Revocation must take effect as soon as the credential change commits on the writer.
        configs = IdentityProviderConfig.objects.using(router.db_for_write(IdentityProviderConfig)).select_related(
            "organization"
        )

        if scim_slug:
            try:
                # nosemgrep: idor-lookup-without-org (SCIM bearer token auth, config slug is tenant identifier)
                return configs.get(scim_slug=scim_slug)
            except IdentityProviderConfig.DoesNotExist:
                raise exceptions.AuthenticationFailed("Invalid SCIM slug")

        # Unsalted SHA-256, as personal API keys use: safe to index only because a SCIM token is 256
        # bits of `secrets` output. `check_password` below is still what verifies it.
        try:
            return configs.get(scim_token_digest=hash_key_value(token))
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
