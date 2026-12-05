"""Custom OIDC issuers: an organization admin trusts their own issuer for trusted workloads, so internal tools
can get short-lived project tokens without the curated providers.

PostHog reads the issuer's OpenID Connect discovery document for its JWKS URL, and fetches both only for an
issuer that an enabled policy of the requested project names, so an anonymous caller can't make PostHog
fetch an arbitrary URL. Every fetch goes through `fetch_json_document`.
"""

import ipaddress
from urllib.parse import urlparse

from django.core.cache import cache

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
DISCOVERY_CACHE_TTL_SECONDS = 3600
# A broken issuer is asked again only after this long, so each exchange attempt isn't an outbound fetch.
DISCOVERY_NEGATIVE_CACHE_TTL_SECONDS = 60
_DISCOVERY_CACHE_PREFIX = "workload_custom_issuer_jwks_uri:"
# Apart from the cache entries, so no issuer URL's entry can share a key with another issuer's lock.
_DISCOVERY_LOCK_PREFIX = "workload_custom_issuer_discovery_lock:"
# A policy save reads the issuer past the caches at most this often, so repeated saves can't become a stream of
# fetches. A save in between passes only when the last read succeeded, so it can't fall back on keys the issuer
# has since removed.
FRESH_READ_INTERVAL_SECONDS = 60
_FRESH_READ_PREFIX = "workload_custom_issuer_fresh_read:"
_TRY_AGAIN_MESSAGE = "PostHog is reading this issuer, or couldn't use it a moment ago. Try again in a minute."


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


def _discovery_cache_key(issuer: str) -> str:
    return f"{_DISCOVERY_CACHE_PREFIX}{issuer}"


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


def discover_jwks_uri(issuer: str) -> str:
    """The JWKS URL from the issuer's discovery document, cached, including a failure."""
    key = _discovery_cache_key(issuer)
    cached = cache.get(key)
    if isinstance(cached, dict):
        if "jwks_uri" in cached:
            return cached["jwks_uri"]
        raise CustomIssuerError(cached["error"])
    # One fetch per issuer at a time, so a burst of exchanges for a slow issuer can't hold a worker each. The lock
    # outlasts the fetch's total deadline, which is twice its timeout.
    lock = f"{_DISCOVERY_LOCK_PREFIX}{issuer}"
    if not cache.add(lock, True, timeout=DISCOVERY_FETCH_TIMEOUT_SECONDS * 3):
        raise CustomIssuerError("PostHog is already reading the issuer's discovery document. Try again in a moment.")
    try:
        jwks_uri = _fetch_jwks_uri(issuer)
    except CustomIssuerError as e:
        cache.set(key, {"error": str(e)}, timeout=DISCOVERY_NEGATIVE_CACHE_TTL_SECONDS)
        raise
    finally:
        cache.delete(lock)
    cache.set(key, {"jwks_uri": jwks_uri}, timeout=DISCOVERY_CACHE_TTL_SECONDS)
    return jwks_uri


def check_custom_issuer(issuer: str) -> None:
    """Read the issuer's discovery document and keys now, past the caches. An admin learns about a broken issuer
    when they save the policy rather than when a workload first asks for a token, and a key the issuer removed
    stops verifying once the policy is saved. A failed read leaves the caches alone, because other policies'
    workloads may still use them."""
    # Deferred because `posthog.api.oauth` imports its views, which import the token exchange, which imports this
    # module.
    from posthog.api.oauth.client_assertion import (  # noqa: PLC0415
        JWKS_FETCH_TIMEOUT_SECONDS,
        ClientAssertionError,
        refresh_jwks,
    )

    marker = f"{_FRESH_READ_PREFIX}{issuer}"
    last_read_succeeded = cache.get(marker)
    if last_read_succeeded:
        return
    if last_read_succeeded is False:
        raise CustomIssuerError(_TRY_AGAIN_MESSAGE)
    # Under the exchanges' discovery lock, so a discovery read an exchange started earlier can't overwrite the
    # key URL this read stores. The lock outlasts both fetches' total deadlines, each twice its timeout.
    lock = f"{_DISCOVERY_LOCK_PREFIX}{issuer}"
    if not cache.add(lock, True, timeout=(DISCOVERY_FETCH_TIMEOUT_SECONDS + JWKS_FETCH_TIMEOUT_SECONDS) * 3):
        raise CustomIssuerError(_TRY_AGAIN_MESSAGE)
    try:
        cache.set(marker, False, timeout=FRESH_READ_INTERVAL_SECONDS)
        jwks_uri = _fetch_jwks_uri(issuer)
        try:
            refresh_jwks(jwks_uri, max_keys=CUSTOM_OIDC.jwks_max_keys)
        except ClientAssertionError as e:
            raise CustomIssuerError(f"PostHog couldn't use the issuer's signing keys at {jwks_uri}: {e}.") from e
        # Only once its keys checked out, so a failed save can't point other projects' exchanges at a broken URL.
        cache.set(_discovery_cache_key(issuer), {"jwks_uri": jwks_uri}, timeout=DISCOVERY_CACHE_TTL_SECONDS)
    finally:
        cache.delete(lock)
    cache.set(marker, True, timeout=FRESH_READ_INTERVAL_SECONDS)


def custom_issuer_provider_for(team: Team, issuer: str) -> WorkloadProvider | None:
    """The provider that verifies a token from `issuer` for this project, or None when the project doesn't
    trust the issuer. Raises `CustomIssuerError` when it does but the issuer can't be read."""
    issuer = normalize_issuer(issuer)
    if custom_issuer_url_error(issuer) is not None:
        return None
    if not team.organization.is_feature_available(AvailableFeature.CUSTOM_OIDC_ISSUERS):
        return None
    trusted = (
        WorkloadTrustPolicy.objects.for_team(team.id)
        .filter(provider=CUSTOM_OIDC.key, issuer=issuer, enabled=True)
        .exists()
    )
    if not trusted:
        return None
    return custom_oidc_provider(issuer, discover_jwks_uri(issuer))
