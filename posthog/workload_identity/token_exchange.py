"""Workload token exchange: a workload trades its provider's token for a short-lived project token. IETF WIMSE
and SPIFFE call the caller a workload. Two grants reach it:

- RFC 8693 token exchange, for a CI job. The OIDC token is the subject token, and `resource` names the project.
- A Workload Authorization Grant (WAG), for an agent platform such as Claude Managed Agents. The platform's token
  is an RFC 7523 jwt-bearer assertion, and its `aud_tenant` claim names the project.

The exchange verifies the token against the issuer's keys from the workload provider registry, finds the
project's trust policy that matches the token's claims, and mints a workload access token
(`posthog.auth.WorkloadAccessTokenAuthentication`) that carries the policy's whole scope ceiling. The token acts
as the policy's service account, or without one as the oldest owner of the project's organization. No refresh
token is issued: the workload exchanges again when it needs a new token.
"""

from __future__ import annotations

import re
import math
import time
import uuid
from dataclasses import field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.core.cache import cache
from django.db import OperationalError
from django.utils import timezone

import jwt
import structlog
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePublicKey
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from jwt import PyJWK
from redis.exceptions import RedisError
from rest_framework import status

from posthog.api.id_jag import get_allowed_audiences, get_allowed_resources, sign_access_token
from posthog.api.oauth.client_assertion import ClientAssertionError, JWKSUnavailableError, select_signing_key
from posthog.auth import WORKLOAD_ACCESS_TOKEN_TYPE
from posthog.dataclasses import frozen
from posthog.jwt import ASYMMETRIC_SIGNING_ALGORITHMS
from posthog.models import Team, User
from posthog.models.user import UserType
from posthog.models.workload_trust_policy import (
    WorkloadTrustPolicy,
    WorkloadTrustPolicyRequest,
    workload_trust_policy_grantable_scopes,
    workload_trust_policy_request_url,
    workload_trust_policy_version,
)
from posthog.rate_limit import IPThrottle
from posthog.scopes.catalog import translate_renamed_scopes
from posthog.token_bucket import BucketDecision, BucketUnavailable, Budget, consume
from posthog.utils import get_trusted_client_ip, safe_cache_delete
from posthog.workload_identity.providers import (
    WorkloadClaim,
    WorkloadGrant,
    WorkloadProvider,
    get_supported_workload_providers,
    get_workload_provider_by_issuer,
    normalize_issuer,
    workload_site_url,
)

if TYPE_CHECKING:
    from rest_framework.request import Request
    from rest_framework.views import APIView

logger = structlog.get_logger(__name__)

TOKEN_EXCHANGE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:token-exchange"
SUBJECT_TOKEN_TYPES = frozenset({"urn:ietf:params:oauth:token-type:jwt", "urn:ietf:params:oauth:token-type:id_token"})
ISSUED_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"

WORKLOAD_ACCESS_TOKEN_MAX_LIFETIME_SECONDS = 600
WORKLOAD_TOKEN_CLOCK_SKEW_SECONDS = 30
# The registry pins every JWKS URL, so a provider's key set may be larger than one a client registers.
REGISTRY_JWKS_MAX_KEYS = 32
WORKLOAD_IDENTITY_DOCS_URL = "https://posthog.com/docs/api/oidc"

_RESOURCE_PATH = re.compile(r"^/api/projects/(\d+)/?$")
_AUD_TENANT_PATH = re.compile(r"^/project/(\d{1,18})/?$")

_ADD_POLICY_HINT = "Ask an organization admin to add it as a trusted workload in the project's settings."
# An authorization grant is single use, so only its own short lifetime bounds how long its jti stays in the cache.
AUTHORIZATION_GRANT_MAX_LIFETIME_SECONDS = 300

# Per policy, so the jobs of one policy can't crowd out the jobs of another. A CI run exchanges once per
# hog process and again every few minutes, so a large matrix stays well inside it.
WORKLOAD_EXCHANGE_BUDGET = Budget(burst=300, per_hour=3600)
# Charged for every authorization grant before PostHog looks up a policy or verifies a signature, keyed by the
# project and issuer the grant names. It is twice one policy's budget, because a refused grant counts too.
WORKLOAD_GRANT_ATTEMPT_BUDGET = Budget(burst=600, per_hour=7200)


# Charged per caller IP before the token is verified, so tokens no policy trusts can't make PostHog verify
# signatures and look up policies without limit. CI runners often share egress IPs, so each limit is twice
# what one policy's budget allows.
class WorkloadExchangeIPThrottle(IPThrottle):
    def get_cache_key(self, request: Request, view: APIView) -> str:
        # A forwarded address counts only when every hop is a trusted proxy, so a caller can't pick its bucket.
        ip = get_trusted_client_ip(request) or request.META.get("REMOTE_ADDR") or ""
        return self.cache_format % {"scope": self.scope, "ident": ip}


class WorkloadExchangeBurstThrottle(WorkloadExchangeIPThrottle):
    scope = "workload_exchange_burst"
    rate = "600/minute"


class WorkloadExchangeSustainedThrottle(WorkloadExchangeIPThrottle):
    scope = "workload_exchange_sustained"
    rate = "7200/hour"


WORKLOAD_EXCHANGE_THROTTLE_CLASSES = (WorkloadExchangeBurstThrottle, WorkloadExchangeSustainedThrottle)


class WorkloadExchangeErrorCode(StrEnum):
    INVALID_REQUEST = "workload_invalid_request"
    ISSUER_NOT_ALLOWED = "workload_issuer_not_allowed"
    TOKEN_INVALID = "workload_token_invalid"
    AUDIENCE_MISMATCH = "workload_audience_mismatch"
    NO_MATCHING_POLICY = "workload_no_matching_policy"
    POLICY_REQUEST_PENDING = "workload_policy_request_pending"
    NO_USABLE_SCOPES = "workload_no_usable_scopes"
    SERVICE_ACCOUNT_UNAVAILABLE = "workload_service_account_unavailable"
    AUD_TENANT_INVALID = "workload_aud_tenant_invalid"
    NOT_CONFIGURED = "workload_not_configured"
    PROVIDER_UNAVAILABLE = "workload_provider_unavailable"
    RATE_LIMITED = "workload_rate_limited"


class WorkloadExchangeError(Exception):
    """A refused exchange. The body follows RFC 6749 section 5.2 and adds a stable `error_code` that hog
    shows in agent mode, plus fields the error message needs, such as the approval link."""

    def __init__(
        self,
        code: WorkloadExchangeErrorCode,
        description: str,
        *,
        oauth_error: str = "invalid_grant",
        http_status: int = status.HTTP_400_BAD_REQUEST,
        details: dict[str, Any] | None = None,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(description)
        self.code = code
        self.description = description
        self.oauth_error = oauth_error
        self.http_status = http_status
        self.details = details or {}
        self.retry_after = retry_after

    def body(self) -> dict[str, Any]:
        return {
            "error": self.oauth_error,
            "error_description": self.description,
            "error_code": self.code.value,
            "error_uri": f"{WORKLOAD_IDENTITY_DOCS_URL}#{self.code.value}",
            **self.details,
            **({} if self.retry_after is None else {"retry_after": self.retry_after}),
        }


@frozen
class VerifiedWorkload:
    """What a verified OIDC token says about the workload, read through its provider's registry entry."""

    subject: str
    subject_name: str
    # The token's value for each condition claim the provider allows. A claim the token lacks, or holds
    # as an empty or non-scalar value, is left out, so a policy that requires it never matches.
    condition_claims: dict[str, str]
    # The claims an activity log entry records, with the same rules.
    recorded_claims: dict[str, str]

    def match_filter(self, provider: WorkloadProvider) -> dict[str, Any]:
        """The lookup a policy or a pending request must pass to match this workload.

        The stored provider and issuer must both name the provider that verified the token, so a row written
        for another provider, or for one no longer in the registry, never matches.
        `conditions <@ token claims` holds only when each stored key is present in the token with the same
        string value, so a condition can never be skipped, and a token that lacks a condition claim matches
        nothing that sets it."""
        return {
            "provider": provider.key,
            "issuer": normalize_issuer(provider.issuer),
            "subject": self.subject,
            "subject_name": self.subject_name,
            "conditions__contained_by": self.condition_claims,
        }

    def claims_sent(self, provider: WorkloadProvider) -> dict[str, Any]:
        """The claims an error echoes back, so the caller can see why no policy matched."""
        return {
            "provider": provider.key,
            "subject": self.subject,
            "subject_name": self.subject_name,
            "conditions": self.condition_claims,
        }


@frozen
class IssuedWorkloadAccessToken:
    access_token: str = field(repr=False)
    scopes: list[str]
    expires_in_seconds: int
    policy_id: str


def _not_configured() -> WorkloadExchangeError:
    return WorkloadExchangeError(
        WorkloadExchangeErrorCode.NOT_CONFIGURED,
        "Workload token exchange is not configured on this server.",
        oauth_error="server_error",
        http_status=status.HTTP_500_INTERNAL_SERVER_ERROR,
    )


def _site_url() -> str:
    site_url = workload_site_url()
    if not site_url:
        raise _not_configured()
    return site_url


def _team_id_from_resource(resource: str) -> int:
    site_url = _site_url()
    resource = resource.strip()
    match = _RESOURCE_PATH.match(resource[len(site_url) :]) if resource.startswith(f"{site_url}/") else None
    if match is None:
        raise WorkloadExchangeError(
            WorkloadExchangeErrorCode.INVALID_REQUEST,
            f"Set resource to the project's API URL, for example {site_url}/api/projects/<project id>.",
            oauth_error="invalid_target",
        )
    return int(match.group(1))


def _provider_for(subject_token: str, grant: WorkloadGrant) -> WorkloadProvider:
    try:
        # The issuer picks which provider's keys verify the token, so it has to be read before the
        # signature can be checked. Nothing else from this unverified read is trusted: the verified
        # decode below checks the issuer again.
        # nosemgrep: python.jwt.security.unverified-jwt-decode.unverified-jwt-decode
        unverified = jwt.decode(subject_token, options={"verify_signature": False})
    except jwt.PyJWTError:
        raise WorkloadExchangeError(WorkloadExchangeErrorCode.TOKEN_INVALID, "subject_token is not a readable JWT.")
    issuer = str(unverified.get("iss") or "")
    found = get_workload_provider_by_issuer(issuer)
    # Each grant takes its own providers' tokens, so a token never runs under rules written for the other grant.
    provider = found if found is not None and found.grant == grant else None
    if provider is None:
        supported = [provider.name for provider in get_supported_workload_providers() if provider.grant == grant]
        raise WorkloadExchangeError(
            WorkloadExchangeErrorCode.ISSUER_NOT_ALLOWED,
            f"PostHog doesn't trust OIDC tokens from issuer {issuer!r}. Only the supported providers are trusted.",
            details={"issuer": issuer[:255], "supported_providers": supported},
        )
    return provider


def _claim_string(value: Any) -> str | None:
    """A claim value as the string a policy compares it with, or None when it can't equal any condition.
    Policies store only non-empty strings, so an empty, null, list or object claim matches nothing. Postgres
    refuses a NUL character in text and jsonb, so a value holding one is treated as absent too."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str) and value and "\x00" not in value:
        return value
    return None


def _claims_by_name(token_claims: dict[str, Any], wanted: tuple[WorkloadClaim, ...]) -> dict[str, str]:
    values = {claim.name: _claim_string(token_claims.get(claim.name)) for claim in wanted}
    return {name: value for name, value in values.items() if value is not None}


def _required_claim(token_claims: dict[str, Any], claim: WorkloadClaim) -> str:
    value = _claim_string(token_claims.get(claim.name))
    if value is None:
        raise WorkloadExchangeError(
            WorkloadExchangeErrorCode.TOKEN_INVALID,
            f"The OIDC token has no value for {claim.label} (claim {claim.name}).",
        )
    return value


def _signing_key(provider: WorkloadProvider, subject_token: str) -> PyJWK:
    jwks_url = provider.jwks_url_for_subject(_unverified_issuer_subject(provider, subject_token))
    if jwks_url is None:
        raise WorkloadExchangeError(WorkloadExchangeErrorCode.TOKEN_INVALID, "The token's issuer isn't valid.")
    try:
        key = select_signing_key(jwks_url, subject_token, max_keys=REGISTRY_JWKS_MAX_KEYS)
    except JWKSUnavailableError:
        raise WorkloadExchangeError(
            WorkloadExchangeErrorCode.PROVIDER_UNAVAILABLE,
            f"Couldn't fetch {provider.name}'s signing keys. Try again in a minute.",
            oauth_error="temporarily_unavailable",
            http_status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    except ClientAssertionError as e:
        raise WorkloadExchangeError(
            WorkloadExchangeErrorCode.TOKEN_INVALID, f"Couldn't find the key that signed the OIDC token: {e}"
        )
    if key.algorithm_name not in ASYMMETRIC_SIGNING_ALGORITHMS or not isinstance(
        key.key, (RSAPublicKey, EllipticCurvePublicKey)
    ):
        raise WorkloadExchangeError(
            WorkloadExchangeErrorCode.TOKEN_INVALID, "The OIDC token's signing key isn't an RSA or EC key."
        )
    return key


def _unverified_issuer_subject(provider: WorkloadProvider, token: str) -> str:
    """For an issuer per subject, the subject named by the token's issuer, which picks the keys to verify it with.
    The verified pass checks that the signed issuer and subject claim agree with it."""
    if not provider.issuer_per_subject:
        return ""
    # nosemgrep: python.jwt.security.unverified-jwt-decode.unverified-jwt-decode
    issuer = normalize_issuer(str(jwt.decode(token, options={"verify_signature": False}).get("iss") or ""))
    return issuer.removeprefix(f"{normalize_issuer(provider.issuer)}/")


def _audiences(provider: WorkloadProvider) -> list[str]:
    """A CI job asks its provider for a token with this deployment as the audience. An authorization grant names
    the authorization server the platform discovered, which on Cloud can be the OAuth proxy."""
    if provider.grant == WorkloadGrant.AUTHORIZATION_GRANT:
        return get_allowed_audiences()
    return [workload_site_url()]


def _check_token_type(provider: WorkloadProvider, token: str) -> None:
    if not provider.token_type:
        return
    try:
        token_type = jwt.get_unverified_header(token).get("typ")
    except jwt.PyJWTError:
        raise WorkloadExchangeError(WorkloadExchangeErrorCode.TOKEN_INVALID, "The token's header isn't readable.")
    if token_type != provider.token_type:
        raise WorkloadExchangeError(
            WorkloadExchangeErrorCode.TOKEN_INVALID, f"The token's typ header must be {provider.token_type}."
        )


def _verify_subject_token(subject_token: str, provider: WorkloadProvider) -> tuple[VerifiedWorkload, dict[str, Any]]:
    """Verify the token and return what it says about the workload and its verified claims, or raise."""
    _check_token_type(provider, subject_token)
    key = _signing_key(provider, subject_token)
    audiences = _audiences(provider)
    required = ["iss", "aud", "exp", "iat", provider.subject_claim.name, provider.subject_name_claim.name]
    if provider.grant == WorkloadGrant.AUTHORIZATION_GRANT:
        required.append("jti")
    try:
        claims = jwt.decode(
            subject_token,
            key=key,
            algorithms=[key.algorithm_name],
            audience=audiences,
            leeway=WORKLOAD_TOKEN_CLOCK_SKEW_SECONDS,
            options={"require": required},
        )
    except jwt.ExpiredSignatureError:
        raise WorkloadExchangeError(WorkloadExchangeErrorCode.TOKEN_INVALID, "The OIDC token has expired.")
    except jwt.InvalidAudienceError:
        raise WorkloadExchangeError(
            WorkloadExchangeErrorCode.AUDIENCE_MISMATCH,
            f"The token's audience must be {audiences[0]}. Ask your provider for a token with that audience.",
        )
    except jwt.MissingRequiredClaimError as e:
        raise WorkloadExchangeError(WorkloadExchangeErrorCode.TOKEN_INVALID, f"The OIDC token has no {e.claim} claim.")
    except jwt.PyJWTError as e:
        logger.info("workload_token_exchange_rejected", provider=provider.key, error_type=type(e).__name__)
        raise WorkloadExchangeError(WorkloadExchangeErrorCode.TOKEN_INVALID, "The OIDC token could not be verified.")

    expires_at = claims["exp"]
    if not isinstance(expires_at, int | float):
        raise WorkloadExchangeError(
            WorkloadExchangeErrorCode.TOKEN_INVALID, "The OIDC token's exp claim must be numeric."
        )

    subject = _required_claim(claims, provider.subject_claim)
    if normalize_issuer(str(claims.get("iss") or "")) != provider.issuer_for_subject(subject):
        raise WorkloadExchangeError(WorkloadExchangeErrorCode.TOKEN_INVALID, "The OIDC token could not be verified.")
    name = provider.subject_also_in_claim
    if name is not None and _claim_string(claims.get(name)) != subject:
        raise WorkloadExchangeError(
            WorkloadExchangeErrorCode.TOKEN_INVALID,
            f"The job runs in another {provider.subject_claim.label.lower()} than the one its token names "
            f"(claim {name}), and {provider.name} tokens from such jobs aren't trusted.",
        )
    workload = VerifiedWorkload(
        subject=subject,
        subject_name=_required_claim(claims, provider.subject_name_claim),
        condition_claims=_claims_by_name(claims, provider.condition_claims),
        recorded_claims=_claims_by_name(claims, provider.recorded_claims),
    )
    return workload, claims


def _charge(key: str, budget: Budget, refusal: str) -> None:
    decision = consume(key, budget)
    match decision:
        case BucketUnavailable():
            logger.warning("workload_exchange_rate_limit_unavailable", error=decision.error)
        case BucketDecision(allowed=False):
            raise WorkloadExchangeError(
                WorkloadExchangeErrorCode.RATE_LIMITED,
                f"{refusal} Try again in {decision.retry_after} seconds.",
                oauth_error="temporarily_unavailable",
                http_status=status.HTTP_429_TOO_MANY_REQUESTS,
                retry_after=decision.retry_after,
            )


def _charge_exchange(policy: WorkloadTrustPolicy) -> None:
    """Charged per policy once a policy matched, so a run the policy doesn't trust, such as another branch of
    the same repository, can't use up the budget of the runs it does trust."""
    _charge(f"workload_exchange_rate:{policy.pk}", WORKLOAD_EXCHANGE_BUDGET, "This workload exchanged too many tokens.")


def check_exchange_attempts(request: Request, view: APIView) -> None:
    for throttle_class in WORKLOAD_EXCHANGE_THROTTLE_CLASSES:
        throttle = throttle_class()
        if not throttle.allow_request(request, view):
            retry_after = max(1, math.ceil(throttle.wait() or 0))
            raise WorkloadExchangeError(
                WorkloadExchangeErrorCode.RATE_LIMITED,
                f"Too many token exchanges came from this address. Try again in {retry_after} seconds.",
                oauth_error="temporarily_unavailable",
                http_status=status.HTTP_429_TOO_MANY_REQUESTS,
                retry_after=retry_after,
            )


def find_matching_policy(
    team_id: int, provider: WorkloadProvider, workload: VerifiedWorkload
) -> WorkloadTrustPolicy | None:
    """The project's enabled policy for this subject whose every condition equals the token's claim.

    When several match, the one with more conditions wins, then the oldest, so adding a broader policy
    never changes which policy an existing workload runs under.
    """
    candidates = WorkloadTrustPolicy.objects.for_team(team_id).filter(**workload.match_filter(provider), enabled=True)
    matching = list(candidates)
    matching.sort(key=lambda policy: (-len(policy.conditions), policy.created_at))
    return matching[0] if matching else None


def _pending_request_for(
    team_id: int, provider: WorkloadProvider, workload: VerifiedWorkload
) -> WorkloadTrustPolicyRequest | None:
    return (
        WorkloadTrustPolicyRequest.objects.for_team(team_id)
        .filter(
            **workload.match_filter(provider),
            status=WorkloadTrustPolicyRequest.Status.PENDING,
            expires_at__gt=timezone.now(),
        )
        .order_by("-created_at")
        .first()
    )


def _principal(policy: WorkloadTrustPolicy, organization_id: Any) -> User:
    """The user the token acts as: the policy's service account, while it is active and in the organization."""
    account = User.objects.filter(
        pk=policy.service_account_id,
        is_active=True,
        type=UserType.SERVICE_ACCOUNT,
        organization_membership__organization_id=organization_id,
    ).first()
    if account is None:
        raise WorkloadExchangeError(
            WorkloadExchangeErrorCode.SERVICE_ACCOUNT_UNAVAILABLE,
            "The service account this workload acts as is disabled, deleted or no longer in the organization. "
            "Ask an admin to edit the trust policy.",
            http_status=status.HTTP_403_FORBIDDEN,
            oauth_error="access_denied",
            details={"policy_id": str(policy.pk)},
        )
    return account


def _sign(payload: dict[str, Any]) -> str:
    if not getattr(settings, "OIDC_RSA_PRIVATE_KEY", None):
        raise _not_configured()
    return sign_access_token(payload, token_type=WORKLOAD_ACCESS_TOKEN_TYPE)


def _mint(
    *,
    team_id: int,
    provider: WorkloadProvider,
    workload: VerifiedWorkload,
    expires_at_most: int,
    no_policy_hint: str,
    scope_ceiling: frozenset[str] | None = None,
) -> IssuedWorkloadAccessToken:
    team = Team.objects.select_related("organization").filter(pk=team_id).first()
    if team is not None and team.project_id != team.id:
        # Policies live on a project's own team, so an environment id never has one.
        team = None

    # A project that doesn't exist, or an environment id, reads like a project without a matching policy,
    # so the exchange can't be used to find out which ids exist.
    policy = find_matching_policy(team.id, provider, workload) if team is not None else None
    if team is None or policy is None:
        claims_sent = workload.claims_sent(provider)
        pending = _pending_request_for(team.id, provider, workload) if team is not None else None
        if pending is not None:
            approval_url = workload_trust_policy_request_url(team_id, str(pending.pk))
            raise WorkloadExchangeError(
                WorkloadExchangeErrorCode.POLICY_REQUEST_PENDING,
                f"A workload trust policy for this job is waiting for an admin to approve it: {approval_url}",
                details={"approval_url": approval_url, "project_id": team_id, "claims": claims_sent},
            )
        raise WorkloadExchangeError(
            WorkloadExchangeErrorCode.NO_MATCHING_POLICY,
            f"No workload trust policy in project {team_id} matches this workload. {no_policy_hint}",
            details={"project_id": team_id, "claims": claims_sent},
        )

    _charge_exchange(policy)

    # Checked again at mint time so a scope that became ungrantable after the policy was saved is never issued.
    grantable = workload_trust_policy_grantable_scopes()
    scopes = sorted(scope for scope in translate_renamed_scopes(policy.scopes) if scope in grantable)
    if scope_ceiling is not None:
        scopes = _within_ceiling(scopes, scope_ceiling)
        if not scopes:
            raise WorkloadExchangeError(
                WorkloadExchangeErrorCode.NO_USABLE_SCOPES,
                "None of the scopes the grant or the request names are in the matching workload trust policy.",
                details={"policy_id": str(policy.pk)},
            )
    if not scopes:
        raise WorkloadExchangeError(
            WorkloadExchangeErrorCode.NO_USABLE_SCOPES,
            "The matching workload trust policy grants no scopes a workload token can use. Ask an admin to edit it.",
            details={"policy_id": str(policy.pk)},
        )

    principal = _principal(policy, team.organization_id)

    now = int(time.time())
    expires_at = min(now + WORKLOAD_ACCESS_TOKEN_MAX_LIFETIME_SECONDS, expires_at_most)
    if expires_at <= now:
        raise WorkloadExchangeError(WorkloadExchangeErrorCode.TOKEN_INVALID, "The OIDC token has expired.")
    site_url = _site_url()
    payload: dict[str, Any] = {
        "iss": site_url,
        "aud": site_url,
        "sub": f"workload_trust_policy:{policy.pk}",
        "user_uuid": str(principal.uuid),
        "org_id": str(team.organization_id),
        "team_id": team.id,
        "policy_id": str(policy.pk),
        "policy_name": policy.name,
        "policy_version": workload_trust_policy_version(policy),
        "scope": " ".join(scopes),
        "workload": {
            "provider": provider.key,
            "subject": workload.subject,
            "subject_name": workload.subject_name,
            "claims": workload.recorded_claims,
        },
        "jti": str(uuid.uuid4()),
        "iat": now,
        "exp": expires_at,
    }
    return IssuedWorkloadAccessToken(
        access_token=_sign(payload),
        scopes=scopes,
        expires_in_seconds=expires_at - now,
        policy_id=str(policy.pk),
    )


def exchange_workload_token(*, subject_token: str, subject_token_type: str, resource: str) -> IssuedWorkloadAccessToken:
    if not subject_token:
        raise WorkloadExchangeError(
            WorkloadExchangeErrorCode.INVALID_REQUEST, "subject_token is required.", oauth_error="invalid_request"
        )
    if subject_token_type not in SUBJECT_TOKEN_TYPES:
        raise WorkloadExchangeError(
            WorkloadExchangeErrorCode.INVALID_REQUEST,
            f"subject_token_type must be one of: {', '.join(sorted(SUBJECT_TOKEN_TYPES))}.",
            oauth_error="invalid_request",
        )
    team_id = _team_id_from_resource(resource)
    provider = _provider_for(subject_token, WorkloadGrant.TOKEN_EXCHANGE)
    workload, claims = _verify_subject_token(subject_token, provider)
    # A CI token lives as long as its job, so the project token never outlives it.
    return _mint(
        team_id=team_id,
        provider=provider,
        workload=workload,
        expires_at_most=int(claims["exp"]),
        no_policy_hint="Run `hog ci setup` to request one.",
    )


def team_id_from_aud_tenant(aud_tenant: str) -> int:
    """The project an authorization grant's `aud_tenant` names. It is the project's URL in this deployment, like
    https://us.posthog.com/project/123, with or without the scheme. The host lets the OAuth proxy pick the region."""
    site_url = _site_url()
    site_host = site_url.split("://", 1)[-1]
    value = aud_tenant.strip()
    without_scheme = value.split("://", 1)[1] if value.startswith(f"{site_url.split('://', 1)[0]}://") else value
    match = (
        _AUD_TENANT_PATH.match(without_scheme[len(site_host) :]) if without_scheme.startswith(f"{site_host}/") else None
    )
    if match is None:
        raise WorkloadExchangeError(
            WorkloadExchangeErrorCode.AUD_TENANT_INVALID,
            f"Set aud_tenant to the project's URL, for example {site_url}/project/<project id>.",
        )
    return int(match.group(1))


def _within_ceiling(scopes: list[str], ceiling: frozenset[str]) -> list[str]:
    """The policy's scopes that the ceiling allows. A ceiling that names `x:read` where the policy grants
    `x:write` gets `x:read`."""
    allowed: set[str] = set()
    for scope in scopes:
        if scope in ceiling:
            allowed.add(scope)
        elif scope.endswith(":write") and f"{scope.removesuffix(':write')}:read" in ceiling:
            allowed.add(f"{scope.removesuffix(':write')}:read")
    return sorted(allowed)


def _scope_ceiling(granted: Any, requested: str) -> frozenset[str] | None:
    """The scopes both the grant's signed `scope` claim and the request's `scope` parameter allow, when either
    names any. Neither can widen what the policy grants."""
    ceilings = [
        frozenset(translate_renamed_scopes(value.split()))
        for value in (granted if isinstance(granted, str) else "", requested)
        if value.strip()
    ]
    return frozenset.intersection(*ceilings) if ceilings else None


def _check_resource(resource: str) -> None:
    """The resource the platform asked for, when it named one, must be served by this deployment's tokens."""
    if resource and resource.rstrip("/") not in get_allowed_resources():
        raise WorkloadExchangeError(
            WorkloadExchangeErrorCode.INVALID_REQUEST,
            "The resource isn't served by this PostHog. Use the PostHog MCP server's URL.",
            oauth_error="invalid_target",
        )


def _consume_assertion(provider: WorkloadProvider, workload: VerifiedWorkload, claims: dict[str, Any]) -> str:
    """An authorization grant is good for one token request, so a captured one can't be presented again."""
    issued_at, expires_at = claims["iat"], claims["exp"]
    if not isinstance(issued_at, int | float) or expires_at - issued_at > AUTHORIZATION_GRANT_MAX_LIFETIME_SECONDS:
        raise WorkloadExchangeError(
            WorkloadExchangeErrorCode.TOKEN_INVALID,
            f"The token must expire within {AUTHORIZATION_GRANT_MAX_LIFETIME_SECONDS} seconds of being issued.",
        )
    ttl = max(1, int(expires_at) - int(time.time()) + WORKLOAD_TOKEN_CLOCK_SKEW_SECONDS)
    key = f"workload_grant_jti:{provider.key}:{workload.subject}:{claims['jti']}"
    if not cache.add(key, "1", ttl):
        raise WorkloadExchangeError(WorkloadExchangeErrorCode.TOKEN_INVALID, "The token has already been used.")
    return key


def is_workload_authorization_grant(assertion: str) -> bool:
    """Whether a jwt-bearer assertion is a Workload Authorization Grant rather than an ID-JAG. The `typ` header
    decides, because one issuer can sign both."""
    try:
        token_type = jwt.get_unverified_header(assertion).get("typ")
    except jwt.PyJWTError:
        return False
    return any(
        provider.grant == WorkloadGrant.AUTHORIZATION_GRANT and provider.token_type == token_type
        for provider in get_supported_workload_providers()
    )


def _unverifiable_grant(team_id: int) -> WorkloadExchangeError:
    # One refusal for a project without a policy for the issuer and for a grant that fails verification, so a
    # caller without a real grant can't learn which projects trust which issuers.
    return WorkloadExchangeError(
        WorkloadExchangeErrorCode.NO_MATCHING_POLICY,
        f"The grant could not be verified, or no workload trust policy in project {team_id} trusts its issuer. "
        f"{_ADD_POLICY_HINT}",
        details={"project_id": team_id},
    )


def exchange_workload_authorization_grant(
    *, assertion: str, resource: str, scope: str = ""
) -> IssuedWorkloadAccessToken:
    """A Workload Authorization Grant presented as an RFC 7523 jwt-bearer assertion. Like the CI exchange it takes
    no client authentication: the signed assertion, checked against a trust policy, is the only credential."""
    if not assertion:
        raise WorkloadExchangeError(
            WorkloadExchangeErrorCode.INVALID_REQUEST, "assertion is required.", oauth_error="invalid_request"
        )
    provider = _provider_for(assertion, WorkloadGrant.AUTHORIZATION_GRANT)
    # This grant has no per-IP limit, so a grant without a policy is refused before any key is fetched. The verified
    # pass checks the project and issuer again.
    # nosemgrep: python.jwt.security.unverified-jwt-decode.unverified-jwt-decode
    unverified = jwt.decode(assertion, options={"verify_signature": False})
    team_id = team_id_from_aud_tenant(str(unverified.get("aud_tenant") or ""))
    subject = _unverified_issuer_subject(provider, assertion)
    # Charged before the lookup, so a project with a policy and one without refuse a flood the same way.
    _charge(
        f"workload_grant_attempts:{team_id}:{subject}",
        WORKLOAD_GRANT_ATTEMPT_BUDGET,
        "Too many authorization grants named this project and issuer.",
    )
    trusted = (
        # Canonical, so a missing project or an environment id reads as a project without a policy, as in `_mint`.
        WorkloadTrustPolicy.objects.for_team(team_id, canonical=True)
        .filter(provider=provider.key, issuer=normalize_issuer(provider.issuer), subject=subject, enabled=True)
        .exists()
    )
    if not trusted:
        raise _unverifiable_grant(team_id)

    try:
        workload, claims = _verify_subject_token(assertion, provider)
    except WorkloadExchangeError as error:
        if error.code == WorkloadExchangeErrorCode.TOKEN_INVALID:
            raise _unverifiable_grant(team_id) from error
        raise
    if team_id_from_aud_tenant(str(claims.get("aud_tenant") or "")) != team_id:
        raise WorkloadExchangeError(WorkloadExchangeErrorCode.TOKEN_INVALID, "The token could not be verified.")
    _check_resource(resource)
    scope_ceiling = _scope_ceiling(claims.get("scope"), scope)
    redemption = _consume_assertion(provider, workload, claims)
    try:
        # The grant lives for seconds and is used once, so it doesn't bound the token's lifetime.
        return _mint(
            team_id=team_id,
            provider=provider,
            workload=workload,
            expires_at_most=int(time.time()) + WORKLOAD_ACCESS_TOKEN_MAX_LIFETIME_SECONDS,
            no_policy_hint=_ADD_POLICY_HINT,
            scope_ceiling=scope_ceiling,
        )
    except WorkloadExchangeError as error:
        # No token was issued, so a refusal the caller can retry leaves the grant usable for the retry.
        if error.code == WorkloadExchangeErrorCode.RATE_LIMITED:
            safe_cache_delete(redemption)
        raise
    except (OperationalError, RedisError):
        safe_cache_delete(redemption)
        raise
