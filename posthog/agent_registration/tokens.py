"""Secrets and signed tokens for the auth.md `anonymous` identity type.

The identity assertion is the long-lived secret an agent keeps. It exchanges the assertion at the token
endpoint (RFC 7523 JWT bearer grant) for a short-lived access token. Both are HS256 JWTs signed with
`AGENT_REGISTRATION_SIGNING_KEYS`, because only this deployment mints and reads them.
"""

import hmac
import uuid
import hashlib
import secrets
from dataclasses import field
from datetime import UTC, datetime, timedelta

from django.conf import settings
from django.utils import timezone
from django.utils.crypto import constant_time_compare

import jwt

from posthog.dataclasses import frozen
from posthog.models.agent_registration import REGISTRATION_ID_PREFIX, AgentRegistration
from posthog.models.utils import generate_random_token, hash_key_value

# auth.md models the service-signed assertion on an ID-JAG, so it carries the ID-JAG `typ`.
IDENTITY_ASSERTION_TOKEN_TYPE = "oauth-id-jag+jwt"
# A distinct `typ` keeps every other bearer authenticator from accepting a pre-claim token.
PRE_CLAIM_ACCESS_TOKEN_TYPE = "posthog-agent-registration+jwt"
CLAIM_GRANT_TYPE = "urn:workos:agent-auth:grant-type:claim"

CLAIM_TOKEN_PREFIX = "clm_"
USER_CODE_DIGITS = 6
_ALGORITHM = "HS256"


class RegistrationTokenError(Exception):
    pass


class SigningNotConfiguredError(RegistrationTokenError):
    pass


@frozen
class IdentityAssertion:
    token: str = field(repr=False)
    expires_at: datetime


@frozen
class AssertionClaims:
    registration_id: uuid.UUID
    version: int


@frozen
class PreClaimAccessToken:
    token: str = field(repr=False)
    scopes: list[str]
    expires_in_seconds: int


@frozen
class PreClaimTokenClaims:
    registration_id: uuid.UUID
    scopes: list[str]


def issuer() -> str:
    return (settings.SITE_URL or "").rstrip("/")


def _signing_keys() -> list[str]:
    keys = [key for key in settings.AGENT_REGISTRATION_SIGNING_KEYS if key]
    if not keys or not issuer():
        raise SigningNotConfiguredError("Agent registration signing is not configured on this server")
    return keys


def _ip_hash_keys() -> list[str]:
    keys = [key for key in settings.AGENT_REGISTRATION_IP_HASH_KEYS if key]
    if not keys:
        raise SigningNotConfiguredError("Agent registration address hashing is not configured on this server")
    return keys


def keys_configured() -> bool:
    try:
        _signing_keys()
        _ip_hash_keys()
    except SigningNotConfiguredError:
        return False
    return True


def _encode(payload: dict[str, object], token_type: str) -> str:
    return jwt.encode(payload, _signing_keys()[0], algorithm=_ALGORITHM, headers={"typ": token_type})


def _decode(token: str, token_type: str, required: list[str]) -> dict[str, object]:
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as e:
        raise RegistrationTokenError("The token could not be parsed") from e
    if header.get("typ") != token_type:
        raise RegistrationTokenError("The token has the wrong type")

    for key in _signing_keys():
        try:
            return jwt.decode(
                token,
                key,
                algorithms=[_ALGORITHM],
                audience=issuer(),
                issuer=issuer(),
                leeway=settings.ID_JAG_CLOCK_SKEW_SECONDS,
                options={"require": required},
            )
        except jwt.InvalidSignatureError:
            continue
        except jwt.ExpiredSignatureError as e:
            raise RegistrationTokenError("The token has expired") from e
        except jwt.PyJWTError as e:
            raise RegistrationTokenError("The token is invalid") from e
    raise RegistrationTokenError("The token is invalid")


def _registration_uuid(subject: object) -> uuid.UUID:
    if not isinstance(subject, str) or not subject.startswith(REGISTRATION_ID_PREFIX):
        raise RegistrationTokenError("The token does not name a registration")
    try:
        return uuid.UUID(subject.removeprefix(REGISTRATION_ID_PREFIX))
    except ValueError as e:
        raise RegistrationTokenError("The token does not name a registration") from e


def is_registration_assertion(assertion: str) -> bool:
    """Whether a jwt-bearer assertion claims to come from this deployment rather than an identity provider.

    Only routes the grant. The registration path verifies the signature before it trusts any claim.
    """
    if not issuer():
        return False
    try:
        # nosemgrep: python.jwt.security.unverified-jwt-decode.unverified-jwt-decode -- routing only, verified later
        unverified = jwt.decode(assertion, options={"verify_signature": False})
    except jwt.PyJWTError:
        return False
    return str(unverified.get("iss") or "").rstrip("/") == issuer()


def mint_identity_assertion(registration: AgentRegistration, expires_at: datetime) -> IdentityAssertion:
    now = timezone.now()
    token = _encode(
        {
            "iss": issuer(),
            "aud": issuer(),
            "sub": registration.registration_id,
            "ver": registration.assertion_version,
            "jti": str(uuid.uuid4()),
            "iat": int(now.timestamp()),
            "exp": int(expires_at.timestamp()),
        },
        IDENTITY_ASSERTION_TOKEN_TYPE,
    )
    return IdentityAssertion(token=token, expires_at=expires_at)


def read_identity_assertion(assertion: str) -> AssertionClaims:
    claims = _decode(assertion, IDENTITY_ASSERTION_TOKEN_TYPE, ["iss", "aud", "sub", "exp", "iat", "ver"])
    version = claims["ver"]
    if not isinstance(version, int):
        raise RegistrationTokenError("The token is invalid")
    return AssertionClaims(registration_id=_registration_uuid(claims["sub"]), version=version)


def mint_pre_claim_access_token(registration: AgentRegistration, scopes: list[str]) -> PreClaimAccessToken:
    now = datetime.now(tz=UTC)
    lifetime = settings.AGENT_REGISTRATION_ACCESS_TOKEN_TTL_SECONDS
    # An access token never outlives the registration it acts for.
    expires_at = min(now + timedelta(seconds=lifetime), registration.expires_at)
    token = _encode(
        {
            "iss": issuer(),
            "aud": issuer(),
            "sub": registration.registration_id,
            "scope": " ".join(scopes),
            "jti": str(uuid.uuid4()),
            "iat": int(now.timestamp()),
            "exp": int(expires_at.timestamp()),
        },
        PRE_CLAIM_ACCESS_TOKEN_TYPE,
    )
    return PreClaimAccessToken(
        token=token, scopes=scopes, expires_in_seconds=max(0, int((expires_at - now).total_seconds()))
    )


def is_pre_claim_access_token(token: str) -> bool:
    if token.count(".") != 2:
        return False
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError:
        return False
    return header.get("typ") == PRE_CLAIM_ACCESS_TOKEN_TYPE


def read_pre_claim_access_token(token: str) -> PreClaimTokenClaims:
    claims = _decode(token, PRE_CLAIM_ACCESS_TOKEN_TYPE, ["iss", "aud", "sub", "exp", "iat", "scope"])
    return PreClaimTokenClaims(registration_id=_registration_uuid(claims["sub"]), scopes=str(claims["scope"]).split())


def new_claim_token() -> str:
    return f"{CLAIM_TOKEN_PREFIX}{generate_random_token()}"


def new_claim_attempt_token() -> str:
    return generate_random_token()


def new_user_code() -> str:
    return f"{secrets.randbelow(10**USER_CODE_DIGITS):0{USER_CODE_DIGITS}d}"


def hash_secret(value: str) -> str:
    return hash_key_value(value)


def client_address_hashes(client_address: str) -> list[str]:
    """Keyed hashes of a client address, one for each key, newest first. Without a key, nobody can turn a hash back
    into an address."""
    return [hmac.new(key.encode(), client_address.encode(), hashlib.sha256).hexdigest() for key in _ip_hash_keys()]


def secret_matches(value: str, stored_hash: str | None) -> bool:
    return stored_hash is not None and constant_time_compare(hash_secret(value), stored_hash)
