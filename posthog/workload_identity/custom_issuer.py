"""Custom OIDC issuers: an organization admin trusts their own issuer for trusted workloads, so internal tools
can get short-lived project tokens without the curated providers.

PostHog reads the issuer's OpenID Connect discovery document for its JWKS URL and caches the URL and the key
set as one entry. A policy save reads them, and so does a periodic refresh of every issuer an enabled policy
trusts. The token exchange only reads the cache: it never fetches, so an anonymous caller can't make PostHog
fetch a URL, and a trusted issuer costs the caller no more time than an untrusted one. Every fetch goes through
`fetch_json_document`.
"""

import ipaddress
from urllib.parse import urlparse

from django.core.cache import cache

import structlog

from posthog.constants import AvailableFeature
from posthog.models import Team
from posthog.models.workload_trust_policy import WorkloadTrustPolicy
from posthog.permissions import posthog_feature_flag_enabled
from posthog.security.json_documents import JSONDocumentError, fetch_json_document, https_document_url_error
from posthog.workload_identity.providers import (
    CUSTOM_OIDC,
    WorkloadProvider,
    custom_oidc_provider,
    get_workload_provider_by_issuer,
    normalize_issuer,
)

CUSTOM_OIDC_ISSUERS_FLAG = "workload-custom-oidc-issuers"
ISSUER_MAX_LENGTH = 255
DISCOVERY_PATH = "/.well-known/openid-configuration"
DISCOVERY_MAX_DOCUMENT_SIZE = 64 * 1024
DISCOVERY_FETCH_TIMEOUT_SECONDS = 5
# How often the refresh reads every trusted issuer, so a key the issuer adds starts verifying, and a key it
# removes stops verifying, within this long.
REFRESH_INTERVAL_SECONDS = 5 * 60
# Long enough to ride out an issuer that's down for a while, short enough that its last keys don't verify forever.
ISSUER_CACHE_TTL_SECONDS = 3600
_ISSUER_CACHE_PREFIX = "workload_custom_issuer:"
# Apart from the cache entries, so no issuer URL's entry can share a key with another issuer's lock.
_READ_LOCK_PREFIX = "workload_custom_issuer_read_lock:"
# A save reads the issuer synchronously, so these cap how many request workers saves can hold, failed ones too.
SAVE_READS_PER_ORGANIZATION_PER_MINUTE = 10
SAVE_READS_PER_MINUTE = 100
_SAVE_READS_PREFIX = "workload_custom_issuer_save_reads:"

logger = structlog.get_logger(__name__)


class CustomIssuerError(Exception):
    """The issuer can't be trusted as configured. The message is safe to show to the admin and the caller."""


def custom_issuer_url_error(issuer: str) -> str | None:
    """Why `issuer` can't be a custom issuer, or None. A string-only check, with no DNS lookup."""
    error = https_document_url_error(issuer, what="Issuer")
    if error:
        return error
    if len(issuer) > ISSUER_MAX_LENGTH:
        return f"Issuer can be at most {ISSUER_MAX_LENGTH} characters long."
    # Postgres refuses a NUL in a query parameter, so one would turn the policy lookup into a server error.
    if not issuer.isprintable():
        return "Issuer must not contain control characters."
    parsed = urlparse(issuer)
    # Checked on the text, because urlparse reports an empty query or fragment for a trailing "?" or "#", which
    # would swallow the discovery path appended to the issuer.
    if "?" in issuer or "#" in issuer or parsed.params:
        return "Issuer must not contain a query string or a fragment."
    host = parsed.hostname or ""
    if not host:
        return "Issuer must name a host."
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return "Issuer must name a host, not an IP address."
    provider = get_workload_provider_by_issuer(issuer)
    if provider is not None:
        # The registry provider pins the claims that keep other accounts' workloads out.
        return f"This is {provider.name}'s issuer. Choose {provider.name} as the provider instead."
    return None


def custom_issuers_unavailable_reason(team: Team, distinct_id: str) -> str | None:
    """Why the project can't add or change custom issuer policies, or None when it can."""
    if not team.organization.is_feature_available(AvailableFeature.CUSTOM_OIDC_ISSUERS):
        return "Custom OIDC issuers aren't included in this organization's plan."
    if not posthog_feature_flag_enabled(
        CUSTOM_OIDC_ISSUERS_FLAG, distinct_id, organization_id=team.organization_id, team_id=team.id
    ):
        return "Custom OIDC issuers aren't available for this organization yet."
    return None


def _issuer_cache_key(issuer: str) -> str:
    return f"{_ISSUER_CACHE_PREFIX}{issuer}"


def _fetch_jwks_uri(issuer: str) -> str:
    try:
        document, _ = fetch_json_document(
            f"{issuer}{DISCOVERY_PATH}",
            what="The issuer's discovery document",
            max_size=DISCOVERY_MAX_DOCUMENT_SIZE,
            timeout_seconds=DISCOVERY_FETCH_TIMEOUT_SECONDS,
            user_agent="PostHog-Workload-Identity/1.0",
        )
    except JSONDocumentError as e:
        raise CustomIssuerError(f"{e}.") from e

    # OpenID Connect Discovery requires the document to name exactly the issuer it was fetched for, so a
    # document copied from another issuer can't lend that issuer's keys to this one.
    if normalize_issuer(str(document.get("issuer") or "")) != issuer:
        raise CustomIssuerError(f"The issuer's discovery document must set issuer to {issuer}.")
    jwks_uri = document.get("jwks_uri")
    if not isinstance(jwks_uri, str):
        raise CustomIssuerError("The issuer's discovery document has no jwks_uri.")
    error = https_document_url_error(jwks_uri, what="The discovery document's jwks_uri")
    if error:
        raise CustomIssuerError(f"{error}.")
    return jwks_uri


def _read_issuer(issuer: str) -> bool:
    """Read the issuer's discovery document and keys, and cache both as one entry. Returns False without reading
    when another read of the issuer is running. A failed read raises and leaves the cached entry alone, because
    workloads may still use it."""
    # Deferred because `posthog.api.oauth` imports its views, which import the token exchange, which imports this
    # module.
    from posthog.api.oauth.client_assertion import (  # noqa: PLC0415
        JWKS_FETCH_TIMEOUT_SECONDS,
        ClientAssertionError,
        fetch_jwks,
    )

    # One read per issuer at a time, and the entry is written before the lock is released, so an older read
    # can't overwrite a newer one. The lock outlasts both fetches' total deadlines, each twice its timeout.
    lock = f"{_READ_LOCK_PREFIX}{issuer}"
    if not cache.add(lock, True, timeout=(DISCOVERY_FETCH_TIMEOUT_SECONDS + JWKS_FETCH_TIMEOUT_SECONDS) * 3):
        return False
    try:
        jwks_uri = _fetch_jwks_uri(issuer)
        try:
            keys = fetch_jwks(jwks_uri, max_keys=CUSTOM_OIDC.jwks_max_keys)
        except ClientAssertionError as e:
            raise CustomIssuerError(f"PostHog couldn't use the issuer's signing keys at {jwks_uri}: {e}.") from e
        cache.set(_issuer_cache_key(issuer), {"jwks_uri": jwks_uri, "keys": keys}, timeout=ISSUER_CACHE_TTL_SECONDS)
    finally:
        cache.delete(lock)
    return True


def _within_budget(key: str, limit: int) -> bool:
    """Count one use against a budget that resets every minute."""
    cache.add(key, 0, timeout=60)
    try:
        return cache.incr(key) <= limit
    except ValueError:
        # The minute ended between the two calls.
        cache.set(key, 1, timeout=60)
        return True


def check_custom_issuer(issuer: str, *, organization_id: str) -> None:
    """Read the issuer's discovery document and keys now, past the cache. An admin learns about a broken issuer
    when they save the policy rather than when a workload first asks for a token, and a key the issuer removed
    stops verifying once the policy is saved."""
    if not _within_budget(f"{_SAVE_READS_PREFIX}{organization_id}", SAVE_READS_PER_ORGANIZATION_PER_MINUTE):
        raise CustomIssuerError(
            "Your organization checked too many issuers in the last minute. Wait a minute, then save again."
        )
    if not _within_budget(f"{_SAVE_READS_PREFIX}all", SAVE_READS_PER_MINUTE):
        raise CustomIssuerError("PostHog is checking too many issuers right now. Wait a minute, then save again.")
    if not _read_issuer(issuer):
        raise CustomIssuerError(
            "PostHog is reading this issuer's signing keys right now. Wait a minute, then save again."
        )


def refresh_custom_issuers() -> None:
    """Read every issuer an enabled policy trusts, so exchanges, which only read the cache, see the keys each
    issuer publishes now."""
    issuers = (
        WorkloadTrustPolicy.objects.unscoped()
        .filter(provider=CUSTOM_OIDC.key, enabled=True)
        .order_by()
        .values_list("issuer", flat=True)
        .distinct()
    )
    for issuer in issuers:
        try:
            _read_issuer(issuer)
        except CustomIssuerError as e:
            logger.warning("workload_custom_issuer_refresh_failed", issuer=issuer, error=str(e))


def cached_issuer_keys(issuer: str) -> dict:
    """The issuer's key set as the last read cached it. Raises `CustomIssuerError` when nothing is cached."""
    return _cached_issuer(issuer)["keys"]


def _cached_issuer(issuer: str) -> dict:
    cached = cache.get(_issuer_cache_key(issuer))
    if not isinstance(cached, dict):
        raise CustomIssuerError("PostHog hasn't read this issuer's signing keys yet.")
    return cached


def _rollout_reaches(team: Team, policy: WorkloadTrustPolicy) -> bool:
    """Whether the rollout flag is on for the policy's author, so turning it off stops exchanges for policies
    that already exist. Evaluated locally, so an exchange makes no network call."""
    author = policy.created_by
    return posthog_feature_flag_enabled(
        CUSTOM_OIDC_ISSUERS_FLAG,
        str(author.distinct_id) if author else str(team.organization_id),
        organization_id=team.organization_id,
        team_id=team.id,
        person_properties={"email": author.email} if author else None,
        only_evaluate_locally=True,
    )


def custom_issuer_provider_for(team: Team, issuer: str) -> WorkloadProvider | None:
    """The provider that verifies a token from `issuer` for this project, or None when the project doesn't
    trust the issuer. Raises `CustomIssuerError` when it does but no read of the issuer is cached."""
    issuer = normalize_issuer(issuer)
    if custom_issuer_url_error(issuer) is not None:
        return None
    if not team.organization.is_feature_available(AvailableFeature.CUSTOM_OIDC_ISSUERS):
        return None
    policy = (
        WorkloadTrustPolicy.objects.for_team(team.id)
        .filter(provider=CUSTOM_OIDC.key, issuer=issuer, enabled=True)
        .select_related("created_by")
        .first()
    )
    if policy is None or not _rollout_reaches(team, policy):
        return None
    return custom_oidc_provider(issuer, _cached_issuer(issuer)["jwks_uri"])
