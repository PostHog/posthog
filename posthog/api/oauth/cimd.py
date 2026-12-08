"""
OAuth Client ID Metadata Document (CIMD)
draft-ietf-oauth-client-id-metadata-document-00

Allows MCP clients to use an HTTPS URL as their client_id. The authorization
server fetches client metadata (name, redirect URIs, logo) from that URL,
removing the need for pre-registration or Dynamic Client Registration.
"""

import re
import json
import time
import hashlib
from collections.abc import Callable
from typing import TYPE_CHECKING, TypedDict, cast
from urllib.parse import urlparse

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

import requests
import structlog
import tldextract
import posthoganalytics
from celery import shared_task
from oauth2_provider.models import AbstractApplication
from rest_framework import serializers
from rest_framework.throttling import SimpleRateThrottle

from posthog.exceptions_capture import capture_exception
from posthog.models.oauth import (
    OIDC_SIGNING_KEY_MISSING_MESSAGE,
    CIMDVerificationToken,
    OAuthApplication,
    TokenEndpointAuthMethod,
    find_cimd_verification_token,
    is_loopback_host,
    normalize_cimd_url,
    oidc_signing_key_configured,
    revoke_application_sessions,
)
from posthog.ph_client import ph_scoped_capture
from posthog.rate_limit import IPThrottle
from posthog.scopes.ceilings import filter_self_registered_ceiling, filter_to_unprivileged_scopes
from posthog.scopes.oauth import OIDC_SCOPES
from posthog.security.pinned_requests import PinnedIPAdapter, canonical_host, select_pinned_ip
from posthog.security.url_validation import (
    UNRESOLVED_HOST_REASON,
    has_ambiguous_authority,
    is_url_allowed,
    validate_url_and_pin_ips,
)

from .client_name import sanitize_client_name, validate_cimd_client_name
from .logo_uri import usable_logo_uri
from .provisioning_review import open_review, review_required, start_review

if TYPE_CHECKING:
    from posthog.models.oauth_provisioning import ProvisioningConfig

logger = structlog.get_logger(__name__)

# The signature shared by posthoganalytics.capture and the ph_scoped_capture callable, so
# every function on the capture path can accept either interchangeably. The return is
# `object` because the two disagree on it and no caller uses it.
CapturePhEvent = Callable[..., object]

# Limits per the CIMD specification
CIMD_MAX_DOCUMENT_SIZE = 5 * 1024  # 5KB
CIMD_FETCH_TIMEOUT_SECONDS = 5
# Sized past the refresh task's 30s time_limit, so the sentinel outlives any task it gates.
CIMD_REFRESH_PENDING_TTL_SECONDS = 60

# Cache TTL bounds (seconds)
CIMD_CACHE_DEFAULT_TTL = 3600  # 1 hour
CIMD_CACHE_MIN_TTL = 300  # 5 minutes
CIMD_CACHE_MAX_TTL = 86400  # 24 hours

# What a CIMD client may register as: public, or confidential via an asymmetric key it
# publishes. Every secret-based method is excluded by omission, because CIMD has no
# registration ceremony in which a shared secret could be delivered. An allowlist rather than
# a denylist so a method added to RFC 7591 later is refused until it is deliberately reviewed.
CIMD_SUPPORTED_AUTH_METHODS = frozenset(
    {TokenEndpointAuthMethod.NONE.value, TokenEndpointAuthMethod.PRIVATE_KEY_JWT.value}
)


class CIMDFetchError(Exception):
    """Raised when fetching the CIMD metadata document fails."""

    pass


class CIMDValidationError(Exception):
    """Raised when the CIMD metadata document fails validation."""

    pass


class CIMDSigningKeyMissingError(CIMDValidationError):
    """The instance cannot store any CIMD client, so the metadata document is not at fault.

    Subclasses CIMDValidationError so every caller that already handles a rejected document also
    handles this case without a 500. The /authorize path catches it first to answer server_error.
    """

    def __init__(self) -> None:
        super().__init__(OIDC_SIGNING_KEY_MISSING_MESSAGE)


class CIMDBurstThrottle(IPThrottle):
    """Rate limit new CIMD application creation by IP - burst limit."""

    scope = "cimd_burst"
    rate = "5/minute"


class CIMDSustainedThrottle(IPThrottle):
    """Rate limit new CIMD application creation by IP - sustained limit."""

    scope = "cimd_sustained"
    rate = "10/hour"


class CIMDGlobalThrottle(SimpleRateThrottle):
    """Rate limit total new CIMD application creation across all IPs."""

    scope = "cimd_global"
    rate = "100/hour"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": "global"}


CIMD_THROTTLE_CLASSES: list[type[SimpleRateThrottle]] = [CIMDBurstThrottle, CIMDSustainedThrottle, CIMDGlobalThrottle]


class ComPostHogNamespace(TypedDict, total=False):
    verification_token: str
    scopes: list[str]
    optional_scopes: list[str]
    provisioning: bool


# Functional form required: "com.posthog" is not a valid Python identifier.
CIMDMetadataDocument = TypedDict(
    "CIMDMetadataDocument",
    {
        "client_id": str,
        "client_name": str,
        "redirect_uris": list[str],
        "logo_uri": str,
        "grant_types": list[str],
        "response_types": list[str],
        "token_endpoint_auth_method": str,
        "jwks_uri": str,
        # Legacy top-level token — still read for backwards compatibility.
        "posthog_verification_token": str,
        # Preferred namespace — takes precedence over the legacy top-level key.
        "com.posthog": ComPostHogNamespace,
    },
    total=False,
)


def _public_block_reason(what: str, reason: str | None) -> str:
    """The client-facing reason an SSRF check refused a client-controlled URL.

    Never the raw reason: it can name the address a host resolved to, which would make
    these errors an oracle for DNS answers inside our network.
    """
    if reason == UNRESOLVED_HOST_REASON:
        return f"{what} host name does not resolve"
    return f"{what} host is not a public internet address"


def validate_fetchable_https_url(
    url: str | None, *, perform_dns_check: bool = False, what: str = "URL"
) -> tuple[bool, str | None]:
    """Validate that a client-controlled URL is safe for us to dereference.

    Returns (True, None) if valid, or (False, error_message). ``what`` names the URL in those
    messages, since they reach the client that published it.
    Without perform_dns_check this is a cheap string-only check.
    With perform_dns_check=True it also resolves DNS and blocks private IPs.

    These are safety rules only, so they apply to any partner-published document. The
    stricter shape rules that make a URL usable as a CIMD ``client_id`` live in
    :func:`validate_cimd_url`.
    """
    if not url or not url.startswith("https://"):
        return False, f"{what} must use HTTPS"

    try:
        parsed = urlparse(url)
    except Exception:
        return False, "Invalid URL"

    if parsed.fragment:
        return False, f"{what} must not contain a fragment"
    if parsed.username or parsed.password:
        return False, f"{what} must not contain userinfo"

    if perform_dns_check:
        allowed, reason = is_url_allowed(url)
        if not allowed:
            return False, _public_block_reason(what, reason)

    return True, None


def validate_cimd_url(
    url: str | None, *, perform_dns_check: bool = False, what: str = "CIMD client_id"
) -> tuple[bool, str | None]:
    """
    Validate a CIMD URL for format and optionally SSRF safety.

    Adds the identity requirements a CIMD ``client_id`` carries on top of the safety checks:
    the URL is the client's stable identifier, so it must name a document (a path) and must
    not vary by query string.

    ``what`` names the thing being validated in the returned message. It defaults to the
    OAuth term because these errors usually surface against a ``client_id`` on /authorize,
    but the settings form calls the same value a metadata URL and passes its own label.
    """
    safe, error = validate_fetchable_https_url(url, perform_dns_check=perform_dns_check, what=what)
    if not safe:
        return False, error

    parsed = urlparse(url or "")
    if not parsed.path or parsed.path == "/":
        return False, f"{what} must include a path component"
    if parsed.query:
        return False, f"{what} must not contain query parameters"

    return True, None


def is_cimd_client_id(client_id: str | None) -> bool:
    """Cheap format check: is this a valid CIMD URL shape?"""
    valid, _ = validate_cimd_url(client_id)
    return valid


# A CIMD client is trusted because it serves its metadata document from its client_id URL, and
# its signing keys from its jwks_uri. Each of these services gives anyone a public HTTPS URL with
# content they choose in seconds, so a document served from one does not show that an
# accountable party controls the client.
_TUNNEL_HOST_SUFFIXES = frozenset(
    {
        "trycloudflare.com",  # Cloudflare quick tunnels
        "ngrok.io",
        "ngrok.app",
        "ngrok.dev",
        "ngrok-free.app",
        "ngrok-free.dev",
        "loca.lt",  # localtunnel
        "localtunnel.me",
        "lhr.life",  # localhost.run
        "localhost.run",
        "pinggy.io",
        "pinggy.link",
        "pinggy.online",
        "pinggy-free.link",
        "serveo.net",
        "serveousercontent.com",
        "devtunnels.ms",  # Microsoft dev tunnels
        "ts.net",  # Tailscale Funnel
        "tunnelmole.net",
        "loclx.io",  # LocalXpose
        "zrok.io",
        "sharedwithexpose.com",  # Expose
        "localto.net",  # Localtonet
        "tunnelto.dev",
        "srv.us",
    }
)

_REQUEST_BIN_HOST_SUFFIXES = frozenset(
    {
        "webhook.site",
        "m.pipedream.net",  # RequestBin
        "requestcatcher.com",
        "beeceptor.com",
        "mocky.io",
        "mockbin.io",
        "mockbin.org",
        "postb.in",
        "hookbin.com",
        "requestinspector.com",
        "httpbin.org",
        "quickmock.dev",
    }
)

_JSON_AND_PASTE_HOST_SUFFIXES = frozenset(
    {
        "jsonbin.io",
        "npoint.io",
        "jsonblob.com",
        "jsonkeeper.com",
        "jsonstorage.net",
        "extendsclass.com",
        "gist.githubusercontent.com",
        "raw.githubusercontent.com",
        "pastebin.com",
        "paste.rs",
        "rentry.co",
        "rentry.org",
        "dpaste.org",
        "dpaste.com",
        "hastebin.com",
        "surge.sh",
        "tiiny.site",
        "x0.at",
        "0x0.st",
    }
)

# Public instances of editors, forges and storage where any visitor can publish a page or a file,
# so a document there says nothing about who controls the client.
_PUBLIC_EDITABLE_HOST_SUFFIXES = frozenset(
    {
        "etherpad.wikimedia.org",
        "pad.riseup.net",
        "pad.systemli.org",
        "pad.tetaneutral.net",
        "textdb.online",
        "git.kaki87.net",
        "play.min.io",
    }
)
THROWAWAY_HOST_SUFFIXES: frozenset[str] = (
    _TUNNEL_HOST_SUFFIXES | _REQUEST_BIN_HOST_SUFFIXES | _JSON_AND_PASTE_HOST_SUFFIXES | _PUBLIC_EDITABLE_HOST_SUFFIXES
)

THROWAWAY_HOST_MESSAGE = (
    "PostHog doesn't accept client metadata from this host. "
    "Host your client metadata document on a domain you control and use that URL as your client_id."
)

PROVISIONING_CONTENT_TYPE_MESSAGE = (
    "A metadata document that sets com.posthog.provisioning must be served with Content-Type: application/json."
)

THROWAWAY_JWKS_HOST_MESSAGE = (
    "PostHog doesn't accept a jwks_uri on this host, because it is not a host you control. "
    "Publish your JWKS on a domain you control and set that URL as jwks_uri in your client metadata."
)


# Built in, with no network fetch of the list. Private suffixes count as public ones, so two
# tenants of one hosting service, such as a.github.io and b.github.io, are different domains.
_DOMAIN_PARTS = tldextract.TLDExtract(suffix_list_urls=(), include_psl_private_domains=True)


def _url_host(url: str) -> str:
    try:
        host = urlparse(url).hostname or ""
    except ValueError:
        return ""
    # The form requests connects to, so the checks judge the host PostHog actually fetches.
    return canonical_host(host.rstrip("."))


def registrable_domain(url: str) -> str:
    return _DOMAIN_PARTS(_url_host(url)).top_domain_under_public_suffix


def jwks_uri_shares_client_domain(client_id: str, jwks_uri: str) -> bool:
    """The keys must come from the domain that the client_id names, so whoever controls that
    domain also controls the keys. A subdomain is fine; another domain is not."""
    domain = registrable_domain(client_id)
    return bool(domain) and domain == registrable_domain(jwks_uri)


def jwks_domain_mismatch_message(client_id: str) -> str:
    return (
        f"jwks_uri must be on the same domain as your client_id ({registrable_domain(client_id)} "
        "or one of its subdomains). Publish your JWKS there and set that URL as jwks_uri in your client metadata."
    )


def redirect_uri_shares_client_domain(client_id: str, redirect_uri: str) -> bool:
    """A redirect must land on the domain that the client_id names, so editing the document alone
    cannot send authorization codes to another site. A private-use scheme must be that domain
    reversed (com.example.app for example.com), as RFC 8252 section 7.1 requires, because
    browser launch schemes such as googlechromes: open whatever address follows them. Loopback and
    Chrome extension (<extension id>.chromiumapp.org, which Chrome hands to that extension without
    loading it) redirects return to the user's own device."""
    domain = registrable_domain(client_id)
    scheme = redirect_uri.partition(":")[0].lower()
    if not re.fullmatch(r"[a-z][a-z0-9+.-]*", scheme):
        return False
    if scheme not in ("http", "https"):
        return bool(domain) and domain == registrable_domain(f"https://{'.'.join(reversed(scheme.split('.')))}")
    host = _url_host(redirect_uri)
    if is_loopback_host(host) or host.endswith(".chromiumapp.org"):
        return True
    return bool(domain) and domain == registrable_domain(redirect_uri)


def is_throwaway_host(url: str) -> bool:
    host = _url_host(url)
    return any(host == suffix or host.endswith(f".{suffix}") for suffix in THROWAWAY_HOST_SUFFIXES)


def _cache_key(url: str) -> str:
    url_hash = hashlib.sha256(url.encode()).hexdigest()
    return f"cimd:metadata:{url_hash}"


def _fetch_lock_key(url: str) -> str:
    url_hash = hashlib.sha256(url.encode()).hexdigest()
    return f"cimd:fetching:{url_hash}"


def _parse_cache_ttl(response: requests.Response) -> int:
    """Extract cache TTL from HTTP headers, clamped to [min, max]."""
    cache_control = response.headers.get("Cache-Control", "")
    for directive in cache_control.split(","):
        directive = directive.strip().lower()
        if directive.startswith("max-age="):
            try:
                max_age = int(directive.split("=", 1)[1])
                return max(CIMD_CACHE_MIN_TTL, min(max_age, CIMD_CACHE_MAX_TTL))
            except (ValueError, IndexError):
                pass
    return CIMD_CACHE_DEFAULT_TTL


def fetch_client_json_document(
    url: str,
    *,
    what: str,
    max_size: int = CIMD_MAX_DOCUMENT_SIZE,
    user_agent: str = "PostHog-CIMD/1.0",
    require_identity_url_shape: bool = True,
) -> tuple[dict, requests.Response]:
    """Fetch a client-controlled JSON document over HTTPS with the full hardening set.

    Shared by the CIMD metadata document and the JWKS a private_key_jwt client publishes,
    so both partner-controlled URLs we dereference get identical protections: SSRF
    validation including a DNS check, no redirects, a byte cap enforced both from
    Content-Length and incrementally, and a total transfer deadline so a slow-drip server
    can't hold a worker open.

    ``require_identity_url_shape`` applies the extra CIMD ``client_id`` shape rules. A
    ``jwks_uri`` is an ordinary document reference rather than an identifier, so it passes
    False and stays free to carry a query string.

    Returns the parsed JSON object and the response, the latter so callers can read cache
    headers. Raises CIMDValidationError for an unsafe URL or oversized/invalid body,
    CIMDFetchError for network and HTTP failures.
    """
    if require_identity_url_shape:
        valid, error = validate_cimd_url(url)
    else:
        valid, error = validate_fetchable_https_url(url, what=what)
    if not valid:
        raise CIMDValidationError(error)

    # The SSRF check resolves the host, and requests would resolve it a second time when
    # it opens the connection. The client controls this URL and its DNS, so it can answer
    # the first lookup with a public address and the second with an internal one. Pinning
    # the connection to the addresses we actually validated closes that rebinding window;
    # PinnedIPAdapter keeps the original hostname for SNI and certificate verification.
    verdict = validate_url_and_pin_ips(url)
    if not verdict.allowed:
        raise CIMDValidationError(_public_block_reason(what, verdict.reason))

    adapter = PinnedIPAdapter()
    hostname = (urlparse(url).hostname or "").lower()
    chosen_ip = select_pinned_ip(verdict.pinned_ips)
    if chosen_ip is not None:
        adapter.pin(hostname, chosen_ip)

    # Validation above rejects any non-HTTPS URL, so only the https adapter is mounted.
    session = requests.Session()
    session.mount("https://", adapter)

    try:
        response = session.get(
            url,
            timeout=CIMD_FETCH_TIMEOUT_SECONDS,
            headers={
                "Accept": "application/json",
                "User-Agent": user_agent,
            },
            stream=True,
            allow_redirects=False,
        )
    except requests.RequestException as e:
        session.close()
        # The exception text can carry the pinned IP and connection internals, so the client
        # gets the kind of failure and the full exception stays on the chained cause.
        if isinstance(e, requests.Timeout):
            raise CIMDFetchError(f"{what} fetch timed out after {CIMD_FETCH_TIMEOUT_SECONDS} seconds") from e
        if isinstance(e, requests.exceptions.SSLError):
            raise CIMDFetchError(f"{what} fetch failed: the TLS certificate could not be verified") from e
        if isinstance(e, requests.ConnectionError):
            raise CIMDFetchError(f"{what} fetch failed: could not connect") from e
        raise CIMDFetchError(f"{what} fetch failed") from e

    try:
        if response.is_redirect or response.is_permanent_redirect:
            raise CIMDFetchError(f"{what} endpoint returned a redirect, and redirects are not allowed")
        if response.status_code != 200:
            raise CIMDFetchError(f"{what} endpoint did not return HTTP 200")

        # Early reject if Content-Length exceeds limit
        content_length = response.headers.get("Content-Length")
        if content_length:
            try:
                if int(content_length) > max_size:
                    raise CIMDValidationError(f"{what} exceeds {max_size} byte limit")
            except ValueError:
                pass  # Non-numeric Content-Length; fall through to incremental size check

        # Read incrementally to avoid buffering unbounded responses.
        # Also enforce a total transfer deadline so a slow-drip server
        # (1 byte per recv, just under the per-recv timeout) can't keep
        # the connection open indefinitely.
        deadline = time.monotonic() + CIMD_FETCH_TIMEOUT_SECONDS * 2
        chunks: list[bytes] = []
        bytes_read = 0
        for chunk in response.iter_content(chunk_size=4096):
            bytes_read += len(chunk)
            if bytes_read > max_size:
                raise CIMDValidationError(f"{what} exceeds {max_size} byte limit")
            chunks.append(chunk)
            if time.monotonic() > deadline:
                raise CIMDFetchError(f"{what} fetch exceeded total time limit")
        body = b"".join(chunks)
    finally:
        response.close()
        session.close()

    try:
        parsed = json.loads(body)
    except Exception as e:
        raise CIMDValidationError(f"{what} is not valid JSON") from e

    if not isinstance(parsed, dict):
        raise CIMDValidationError(f"{what} must be a JSON object")
    return parsed, response


def _resolve_grant_type(metadata: CIMDMetadataDocument) -> str:
    """The one grant type the application row gets, from the document's `grant_types`.

    An application holds a single grant type. `authorization_code` wins whenever the document
    declares it, and a document without `grant_types` means `authorization_code` (RFC 7591
    section 2), so every client registered before the device grant keeps its grant. Only a
    document that declares the device grant without `authorization_code` gets the device grant.
    """
    grant_types = metadata.get("grant_types")
    if (
        isinstance(grant_types, list)
        and AbstractApplication.GRANT_DEVICE_CODE in grant_types
        and "authorization_code" not in grant_types
    ):
        return AbstractApplication.GRANT_DEVICE_CODE
    return AbstractApplication.GRANT_AUTHORIZATION_CODE


def fetch_cimd_metadata(
    url: str, stored_redirect_uris: frozenset[str] = frozenset()
) -> tuple[CIMDMetadataDocument, int]:
    """
    Fetch and validate a CIMD metadata document.

    ``stored_redirect_uris`` are the ones the application already holds. They skip the domain
    check, so a client registered before it keeps refreshing its scopes and organization link.

    Returns (metadata, cache_ttl_seconds).
    Raises CIMDFetchError on network/HTTP errors, CIMDValidationError on invalid content.
    """
    parsed, response = fetch_client_json_document(url, what="Metadata document")
    # The fetcher guarantees a JSON object; whether its keys match the TypedDict is what the
    # validation below establishes.
    metadata = cast(CIMDMetadataDocument, parsed)

    # client_id MUST match the URL (simple string comparison per spec)
    if metadata.get("client_id") != url:
        raise CIMDValidationError("client_id in the metadata document does not match the URL it was fetched from")

    # A client that only uses the device grant never receives a redirect, so it may leave
    # redirect_uris out.
    device_only = _resolve_grant_type(metadata) == AbstractApplication.GRANT_DEVICE_CODE
    redirect_uris = metadata.get("redirect_uris", [])
    if not isinstance(redirect_uris, list) or (not redirect_uris and not device_only):
        raise CIMDValidationError("Metadata document must contain a non-empty redirect_uris array")

    for uri in redirect_uris:
        if not isinstance(uri, str) or not uri.strip():
            raise CIMDValidationError("Each redirect_uri must be a non-empty string")

        # Reject whitespace in URIs — they're stored space-separated, so embedded
        # whitespace would be interpreted as multiple redirect URIs by the model.
        if re.search(r"\s", uri):
            raise CIMDValidationError("redirect_uri must not contain whitespace")

        # Control characters and ambiguous authorities parse differently here, in the redirect
        # validator and in browsers, so the host the domain check sees may not be where codes land.
        if re.search(r"[\x00-\x1f\x7f]", uri) or has_ambiguous_authority(uri):
            raise CIMDValidationError("redirect_uri must not contain control characters or an ambiguous host")

        if uri not in stored_redirect_uris and not redirect_uri_shares_client_domain(url, uri):
            raise CIMDValidationError(
                f"Each redirect_uri must be on the same domain as your client_id ({registrable_domain(url)} "
                "or one of its subdomains), or be a loopback, private-use scheme or Chrome extension redirect."
            )

    # private_key_jwt is the only way for a CIMD client to be confidential: the key is
    # asymmetric, and its public half travels in a document served from the client_id URL
    # itself, so nothing secret has to be delivered out of band.
    auth_method = metadata.get("token_endpoint_auth_method", "none")
    if auth_method not in CIMD_SUPPORTED_AUTH_METHODS:
        raise CIMDValidationError("token_endpoint_auth_method must be 'none' or 'private_key_jwt' for a CIMD client")

    jwks_uri = metadata.get("jwks_uri")
    if auth_method == TokenEndpointAuthMethod.PRIVATE_KEY_JWT.value:
        # Without a key source the client could never be authenticated, so accepting the
        # registration would produce a confidential client that fails every request.
        if not jwks_uri or not isinstance(jwks_uri, str):
            raise CIMDValidationError("token_endpoint_auth_method 'private_key_jwt' requires a jwks_uri")
        if not jwks_uri.startswith("https://"):
            raise CIMDValidationError("jwks_uri must be an https URL")
        if is_throwaway_host(jwks_uri):
            raise CIMDValidationError(THROWAWAY_JWKS_HOST_MESSAGE)
        if not jwks_uri_shares_client_domain(url, jwks_uri):
            raise CIMDValidationError(jwks_domain_mismatch_message(url))
        # A second client-controlled URL we will dereference, so it gets the same SSRF
        # screening as the metadata document itself.
        jwks_allowed, jwks_error = validate_cimd_url(jwks_uri, perform_dns_check=True, what="jwks_uri")
        if not jwks_allowed:
            raise CIMDValidationError(f"jwks_uri is not allowed: {jwks_error}")
    elif jwks_uri is not None:
        # Ignore a key source the client isn't going to authenticate with, rather than
        # storing a URL we would never fetch.
        metadata.pop("jwks_uri", None)

    logo_uri = metadata.get("logo_uri")
    if logo_uri is not None and usable_logo_uri(logo_uri) is None:
        metadata.pop("logo_uri", None)

    # Pads, forges and paste sites serve the text a user typed as HTML or plain text, so a
    # provisioning document that is not served as JSON is not from a server its client runs.
    if _cimd_declares_provisioning(metadata) and not _is_json_media_type(response.headers.get("Content-Type")):
        raise CIMDValidationError(PROVISIONING_CONTENT_TYPE_MESSAGE)

    cache_ttl = _parse_cache_ttl(response)
    return metadata, cache_ttl


def _is_json_media_type(content_type: str | None) -> bool:
    media_type = (content_type or "").split(";", 1)[0].strip().lower()
    return media_type == "application/json" or (media_type.startswith("application/") and media_type.endswith("+json"))


VERIFICATION_CHECK_PATH = "/oauth/cimd/verification-token-check/"
VERIFICATION_CHECK_TIMEOUT_SECONDS = 3
VERIFICATION_TOKEN_MAX_LENGTH = 256


def _verifies_tokens_elsewhere() -> bool:
    """One metadata document serves every region and carries one token, so one instance issues every token.
    Any other instance confirms a published token with that issuer instead of looking it up locally."""
    return bool(settings.CIMD_VERIFICATION_TOKEN_ISSUER_URL)


def _published_verification_tokens(metadata: CIMDMetadataDocument) -> list[str]:
    com_posthog = metadata.get("com.posthog")
    candidates = [
        com_posthog.get("verification_token") if isinstance(com_posthog, dict) else None,
        metadata.get("posthog_verification_token"),
    ]
    return [token for token in candidates if isinstance(token, str) and token]


def _organization_link_issuer(metadata: CIMDMetadataDocument, url: str) -> str | None:
    """The issuer's URL when it confirms one of the document's tokens for this URL, an empty string when it
    confirms none, and None when it could not answer, so the caller keeps what it knew before."""
    tokens = [
        token for token in _published_verification_tokens(metadata) if len(token) <= VERIFICATION_TOKEN_MAX_LENGTH
    ]
    if not tokens:
        return ""
    issuer_url = settings.CIMD_VERIFICATION_TOKEN_ISSUER_URL
    try:
        for token in tokens:
            response = requests.post(
                f"{issuer_url}{VERIFICATION_CHECK_PATH}",
                json={"token": token, "cimd_url": url},
                timeout=VERIFICATION_CHECK_TIMEOUT_SECONDS,
            )
            # The issuer refusing the request is its answer about this token, not a failure to answer, so
            # a partner cannot keep an old link alive by publishing a token the issuer will not read.
            if response.status_code == 400:
                continue
            response.raise_for_status()
            if response.json().get("valid") is True:
                return issuer_url
    except (requests.RequestException, ValueError) as error:
        logger.warning("cimd_verification_check_failed", url=url, error=str(error))
        cache.set(_cache_key(url), True, timeout=CIMD_CACHE_MIN_TTL)
        return None
    return ""


def _resolve_verification_token(
    metadata: CIMDMetadataDocument, url: str, *, capture_ph_event: CapturePhEvent = posthoganalytics.capture
) -> CIMDVerificationToken | None:
    """Look up a verification token from CIMD metadata, preferring the nested
    `com.posthog.verification_token` and falling back to the legacy top-level
    `posthog_verification_token`. Falls back to the top-level token when the nested
    one is absent OR present-but-unrecognized, so a typo'd nested token doesn't drop
    a partner whose legacy token still resolves. Returns the token record, or None.

    A token only resolves at the URL it was issued for. The document is public,
    so a token found here may have been copied from someone else's document —
    `url` is the only thing distinguishing the real publisher from a copier.

    A recognized nested token bound to some other URL resolves to None rather than
    falling through to the legacy field: it means this document is quoting someone
    else's credential, and trying a second one would be working around that."""
    com_posthog = metadata.get("com.posthog")
    if isinstance(com_posthog, dict):
        nested_raw = com_posthog.get("verification_token")
        if nested_raw and isinstance(nested_raw, str):
            token = find_cimd_verification_token(nested_raw)
            if token is not None:
                return token if _token_is_bound_to_url(token, url, capture_ph_event=capture_ph_event) else None

    raw = metadata.get("posthog_verification_token")
    if not raw or not isinstance(raw, str):
        return None
    token = find_cimd_verification_token(raw)
    if token is None:
        return None
    return token if _token_is_bound_to_url(token, url, capture_ph_event=capture_ph_event) else None


def _token_is_bound_to_url(
    token: CIMDVerificationToken, url: str, *, capture_ph_event: CapturePhEvent = posthoganalytics.capture
) -> bool:
    """Whether this token was issued for the document we just fetched.

    Fails closed on tokens with no URL: those pre-date binding and could not be
    migrated automatically, so they must be reissued rather than keep verifying
    any document that quotes them. Also fails closed when the app has no metadata
    URL at all, under its own reason — otherwise it would fall into the mismatch
    branch below and pollute the metric used to spot copied tokens."""
    if not token.cimd_url:
        _capture_verification_rejected(token, url, reason="token_not_bound", capture_ph_event=capture_ph_event)
        return False
    if not url:
        _capture_verification_rejected(token, url, reason="app_url_missing", capture_ph_event=capture_ph_event)
        return False
    if token.cimd_url != normalize_cimd_url(url):
        _capture_verification_rejected(token, url, reason="url_mismatch", capture_ph_event=capture_ph_event)
        return False
    return True


CAPTURE_VERIFICATION_REJECTED_MIN_INTERVAL = 300  # 5 minutes


def _verification_rejected_capture_key(token: CIMDVerificationToken, url: str, reason: str) -> str:
    url_hash = hashlib.sha256(url.encode()).hexdigest()
    return f"cimd:verification_rejected:{token.pk}:{reason}:{url_hash}"


def _capture_verification_rejected(
    token: CIMDVerificationToken,
    url: str,
    *,
    reason: str,
    capture_ph_event: CapturePhEvent = posthoganalytics.capture,
) -> None:
    """`url_mismatch` means a valid token was presented at a document it was not
    issued for, the copied-token case this binding exists to stop. Every rejection
    reason shares this one event rather than getting its own, so the alert on it
    filters on `reason="url_mismatch"`.

    The capture (not the log below) is deduped per (token, url, reason) behind a
    cache sentinel, mirroring `_touch_verification_token`: an unbound legacy token
    or an app with no metadata URL would otherwise recapture on every refresh and
    bury the low-volume url_mismatch signal the alert exists to catch."""
    logger.warning(
        "cimd_verification_token_rejected",
        reason=reason,
        fetched_url=url,
        bound_url=token.cimd_url,
        organization_id=str(token.organization_id),
    )
    sentinel_key = _verification_rejected_capture_key(token, url, reason)
    if not cache.add(sentinel_key, True, timeout=CAPTURE_VERIFICATION_REJECTED_MIN_INTERVAL):
        return
    capture_ph_event(
        distinct_id=str(token.organization_id),
        event="cimd_verification_token_rejected",
        properties={
            "reason": reason,
            "fetched_url": url,
            "bound_url": token.cimd_url,
            "organization_id": str(token.organization_id),
        },
    )


def _resolve_scopes(metadata: CIMDMetadataDocument) -> list[str] | None:
    """Resolve the allow-listed `com.posthog.scopes` for an app, or None when the field
    is absent so callers leave existing scopes untouched. A present field returns a
    (possibly empty) list, capped to grantable scopes by `filter_self_registered_ceiling`. A list of
    only OIDC identity scopes is a sign-in-only client and keeps them as its ceiling.

    Raises CIMDValidationError when the field is present and non-empty but every entry is
    non-grantable. An empty ceiling falls back to the broad UNPRIVILEGED_SCOPES default
    (`effective_ceiling`), so silently storing `[]` here would widen a misconfigured app
    to the full default surface — broader than it asked for. Reject it the way DCR rejects
    an all-stripped `scope` string, so the partner fixes their metadata. An explicitly empty
    list is left as the legitimate "use default" signal, same as an absent field.
    """
    com_posthog = metadata.get("com.posthog")
    if not isinstance(com_posthog, dict):
        return None
    # Untrusted partner JSON: the TypedDict says list[str], but guard the real type.
    raw_scopes: object = com_posthog.get("scopes")
    if not isinstance(raw_scopes, list):
        return None
    filtered = filter_self_registered_ceiling(raw_scopes)
    if raw_scopes and not filtered:
        raise CIMDValidationError(
            "com.posthog.scopes has no scope a CIMD client can be granted. "
            f"Use scopes from scopes_supported in the authorization server metadata, list only "
            f"{', '.join(OIDC_SCOPES)} for a sign-in-only client, or remove the field to use the default scope set"
        )
    return filtered


def _resolve_optional_scopes(metadata: CIMDMetadataDocument) -> list[str] | None:
    """Resolve `com.posthog.optional_scopes` — the declinable subset a partner offers on top
    of its required `scopes`, so a CIMD client gets the same required/optional consent split as
    any other app. Returns None when the field is absent (leave existing scopes untouched),
    otherwise the grantable-filtered list. Unlike `scopes`, an empty result is benign (it just
    means no optional scopes, with no widen-to-default fallback), so a fully non-grantable list
    resolves to `[]` rather than rejecting the registration.
    """
    com_posthog = metadata.get("com.posthog")
    if not isinstance(com_posthog, dict):
        return None
    # Untrusted partner JSON: guard the real type rather than trust the TypedDict.
    raw_optional: object = com_posthog.get("optional_scopes")
    if not isinstance(raw_optional, list):
        return None
    return filter_to_unprivileged_scopes(raw_optional)


def _cimd_declares_provisioning(metadata: CIMDMetadataDocument) -> bool:
    """Whether the document opts its client into being an agentic provisioning partner.

    This is the proof of control that registration turns on. A CIMD client_id is a public
    HTTPS URL that appears in /authorize query strings and in the client's own documentation,
    so a request naming one says nothing about who sent it; the document served from that URL
    is the one thing only its owner can change. Requiring the declaration here is what keeps a
    stranger from conscripting a third party's OAuth client into a provisioning partner, which
    would hand the caller that client's identity and account-request quota, and would flip the
    client's own token exchanges onto an auth method it never agreed to send.

    Strictly ``True``: a truthy string or a non-empty dict is a malformed declaration, and
    treating one as consent would grant capabilities off a typo.
    """
    com_posthog = metadata.get("com.posthog")
    if not isinstance(com_posthog, dict):
        return False
    return com_posthog.get("provisioning") is True


def _resolve_client_authentication(
    metadata: CIMDMetadataDocument, *, allow_confidential: bool
) -> tuple[str, str | None]:
    """Map a validated CIMD document's declared auth method onto ``(client_type, jwks_uri)``.

    A client advertising private_key_jwt is confidential in the RFC 6749 sense even though it
    holds no secret, because it can authenticate; everything else is public and relies on PKCE.
    Those two stored fields are what OAuthApplication.token_endpoint_auth_method reads back.

    ``allow_confidential`` gates the promotion to a registered provisioning partner: the
    document alone is not proof of anything, since the client that publishes it also controls
    it, so an unregistered CIMD client declaring private_key_jwt stays public and keeps relying
    on PKCE as its enforced baseline, rather than being upgraded into an auth method it may
    never actually send. A partner, once registered, keeps upgrading and downgrading in place
    as it edits its document, with no client_id change or operator involved.

    A self-controlled declaration can only ever lower what we require, never raise it — that
    takes partner registration. But the jwks_uri is stored either way, so a client that starts
    signing later (a runtime change PostHog does not control) can still be verified and
    accepted; see ``verify_client_assertion``. The declaration is a menu, not a mandate.
    """
    auth_method = metadata.get("token_endpoint_auth_method", TokenEndpointAuthMethod.NONE.value)
    if auth_method == TokenEndpointAuthMethod.PRIVATE_KEY_JWT.value and allow_confidential:
        return AbstractApplication.CLIENT_CONFIDENTIAL, metadata.get("jwks_uri")
    return AbstractApplication.CLIENT_PUBLIC, metadata.get("jwks_uri")


def _logo_uri_for(metadata: CIMDMetadataDocument, url: str) -> str | None:
    """The document's logo, or else the touch icon at the root of the host that serves the document.

    Many clients publish no `logo_uri`. The fallback comes from the client_id host, which the
    document was fetched from, and not from the self-asserted `client_uri`, so a client cannot
    borrow another site's icon. Where the host has no icon, the screens show the client's initial.
    """
    if logo_uri := metadata.get("logo_uri"):
        return logo_uri
    return usable_logo_uri(f"https://{urlparse(url).netloc}/apple-touch-icon.png")


def _create_cimd_application(
    url: str,
    metadata: CIMDMetadataDocument,
    *,
    allow_confidential: bool = False,
    capture_ph_event: CapturePhEvent = posthoganalytics.capture,
) -> OAuthApplication:
    """Create a new OAuthApplication from CIMD metadata.

    A brand new row has no ``is_provisioning_partner`` state of its own yet, so
    ``allow_confidential`` is the caller's only say in whether a declared private_key_jwt is
    honored on creation; see ``_resolve_client_authentication``.
    """
    client_name = metadata.get("client_name")
    if not isinstance(client_name, str) or not client_name:
        client_name = "CIMD Client"
    else:
        try:
            validate_cimd_client_name(client_name, url)
        except serializers.ValidationError as e:
            raise CIMDValidationError(f"client_name is not allowed: {' '.join(str(d) for d in e.detail)}") from e
    # Escape the partner-controlled name so the stored value is HTML-safe in any sink.
    client_name = sanitize_client_name(client_name)

    redirect_uris = " ".join(metadata.get("redirect_uris") or [])
    logo_uri = _logo_uri_for(metadata, url)
    if _verifies_tokens_elsewhere():
        verification = None
        organization_link_issuer = _organization_link_issuer(metadata, url) or ""
    else:
        verification = _resolve_verification_token(metadata, url, capture_ph_event=capture_ph_event)
        organization_link_issuer = ""
    resolved_scopes = _resolve_scopes(metadata)
    resolved_optional_scopes = _resolve_optional_scopes(metadata)
    if resolved_optional_scopes and not any(":" in scope for scope in resolved_scopes or []):
        raise CIMDValidationError(
            "com.posthog.optional_scopes requires at least one resource scope in com.posthog.scopes"
        )

    client_type, jwks_uri = _resolve_client_authentication(metadata, allow_confidential=allow_confidential)

    app = OAuthApplication(
        client_id=url,
        name=client_name,
        redirect_uris=redirect_uris,
        client_type=client_type,
        jwks_uri=jwks_uri,
        client_secret="",
        authorization_grant_type=_resolve_grant_type(metadata),
        algorithm="RS256",
        skip_authorization=False,
        is_cimd_client=True,
        cimd_metadata_last_fetched=timezone.now(),
        logo_uri=logo_uri,
        organization=verification.organization if verification else None,
        organization_link_issuer=organization_link_issuer,
        scopes=resolved_scopes if resolved_scopes is not None else [],
        optional_scopes=resolved_optional_scopes if resolved_optional_scopes is not None else [],
        user=None,
    )
    app.full_clean()
    app.save()
    if verification is not None:
        _touch_verification_token(verification)
    return app


TOUCH_VERIFICATION_TOKEN_MIN_INTERVAL = 300  # 5 minutes


def _touch_verification_token(token: CIMDVerificationToken) -> None:
    # Bump last_used_at at most once per TOUCH_VERIFICATION_TOKEN_MIN_INTERVAL
    # per token to avoid vacuum / lock-contention pressure on busy partners.
    sentinel_key = f"cimd:token_touched:{token.pk}"
    if not cache.add(sentinel_key, True, timeout=TOUCH_VERIFICATION_TOKEN_MIN_INTERVAL):
        return
    CIMDVerificationToken.objects.filter(pk=token.pk).update(last_used_at=timezone.now())


def _describe_validation_error(error: ValidationError) -> str:
    """Flatten a model ValidationError into one line a partner can act on.

    Field names are safe to name: every field the update writes comes from the document itself,
    which is public by construction.
    """
    error_dict = getattr(error, "message_dict", None)
    if not error_dict:
        return " ".join(error.messages)
    return "; ".join(
        " ".join(messages) if field == NON_FIELD_ERRORS else f"{field}: {' '.join(messages)}"
        for field, messages in error_dict.items()
    )


def _update_cimd_application(
    app: OAuthApplication,
    metadata: CIMDMetadataDocument,
    *,
    allow_confidential: bool = False,
    strict: bool = False,
    capture_ph_event: CapturePhEvent = posthoganalytics.capture,
) -> OAuthApplication:
    """
    Update an existing OAuthApplication from refreshed CIMD metadata.

    On validation failure, refreshes from the database so the caller never
    sees a partially-mutated in-memory object.

    ``strict=True`` turns that rejection into a ``CIMDValidationError`` instead of a kept row.
    Registration asks for it, because a rejected save leaves the row describing an older
    document, and everything registration then decides - the provisioning promotion, the
    client_type it derives from the stored key set, the response it reports - would describe
    metadata the client no longer publishes, with the caller told the fetch succeeded. Every
    other caller leaves it False: a refresh that cannot store a document is a partner keeping
    the config it last published, not a reason to break it.
    """
    client_name = metadata.get("client_name")
    if client_name:
        try:
            validate_cimd_client_name(client_name, app.client_id)
            app.name = sanitize_client_name(client_name)
        except Exception:
            pass  # Keep existing name if new one is invalid

    previous_redirect_uris = set(app.redirect_uris.split())
    app.redirect_uris = " ".join(metadata.get("redirect_uris") or [])
    previous_grant_type = app.authorization_grant_type
    app.authorization_grant_type = _resolve_grant_type(metadata)
    # A document without a logo keeps the stored one, and only an app with none gets the host icon
    if metadata.get("logo_uri") is not None or not app.logo_uri:
        app.logo_uri = _logo_uri_for(metadata, app.client_id)
    app.cimd_metadata_last_fetched = timezone.now()

    # Re-derived on every refresh, in both directions: a registered partner that starts
    # publishing a jwks_uri is promoted to confidential here, and one that stops is demoted
    # back to public rather than being left as a confidential client whose key source has gone
    # away. A non-partner's document never promotes client_type this way, but its jwks_uri is
    # still stored — see _resolve_client_authentication.
    app.client_type, app.jwks_uri = _resolve_client_authentication(
        metadata, allow_confidential=allow_confidential or app.is_provisioning_partner
    )

    # Re-evaluate verification on every refresh so a rotated/removed token
    # unlinks the app on the next fetch.
    linked_issuer: str | None = app.organization_link_issuer
    verification: CIMDVerificationToken | None = None
    if _verifies_tokens_elsewhere():
        new_org = None
        linked_issuer = _organization_link_issuer(metadata, app.client_id)
        if linked_issuer is None:
            linked_issuer = app.organization_link_issuer
    else:
        verification = _resolve_verification_token(metadata, app.client_id, capture_ph_event=capture_ph_event)
        new_org = verification.organization if verification else None
        linked_issuer = ""
    update_fields = [
        "name",
        "redirect_uris",
        "authorization_grant_type",
        "logo_uri",
        "cimd_metadata_last_fetched",
        "client_type",
        "jwks_uri",
    ]

    resolved_scopes = _resolve_scopes(metadata)
    if resolved_scopes is not None:
        app.scopes = resolved_scopes
        update_fields.append("scopes")
    # Refresh `optional_scopes` from the same metadata so the required/optional split never
    # drifts: both fields are rewritten together on every fetch.
    resolved_optional_scopes = _resolve_optional_scopes(metadata)
    if resolved_optional_scopes is not None:
        app.optional_scopes = resolved_optional_scopes
        update_fields.append("optional_scopes")
    old_org_id = app.organization_id
    new_org_id = new_org.id if new_org else None
    if old_org_id != new_org_id:
        app.organization = new_org
        update_fields.append("organization")
    if linked_issuer != app.organization_link_issuer:
        app.organization_link_issuer = linked_issuer
        update_fields.append("organization_link_issuer")

    try:
        app.full_clean()
        # One transaction, so a failed cleanup can't leave the new grant type saved while the sessions
        # issued under the old one stay alive.
        with transaction.atomic():
            # Locked, so a redirect change saved since this refresh read the row can't be overwritten.
            current = (
                OAuthApplication.objects.select_for_update()
                .filter(pk=app.pk)
                .values_list("redirect_uris", flat=True)
                .first()
            )
            if set((current or "").split()) != previous_redirect_uris:
                raise ValidationError({"redirect_uris": "The application changed during the refresh."})
            app.save(update_fields=update_fields)
            if app.authorization_grant_type != previous_grant_type:
                # The grant type decides how refresh tokens rotate and how a revoke sweeps them, and
                # sessions issued under the old rule don't follow the new one. They end here.
                revoke_application_sessions(app)
            elif not set(app.redirect_uris.split()) <= previous_redirect_uris:
                # Users never consented to a new redirect URI, and a live session lets /authorize skip
                # the consent screen. Provisioned keys never pass through a redirect, so they stay.
                revoke_application_sessions(app, include_provisioned_keys=False)
    except ValidationError as e:
        logger.warning("cimd_update_validation_failed", url=app.client_id, error=str(e))
        capture_exception(e)
        # Refresh from DB so we don't return a mutated-but-unsaved object
        app.refresh_from_db()
        if strict:
            raise CIMDValidationError(f"Metadata document was rejected: {_describe_validation_error(e)}") from e
    else:
        if verification is not None:
            _touch_verification_token(verification)
        # No rate-limit re-tiering on verification flips: the partner tier is derived
        # from organization_id at request time (OAuthApplication.partner_tier), so
        # the budgets follow the flip with nothing persisted.
        # Emit a distinct event on org re-linking so a metadata compromise
        # flipping A→B (or A→None, None→A) is visible in analytics, not
        # just buried in the generic refresh event.
        if old_org_id != new_org_id:
            capture_ph_event(
                distinct_id=app.client_id,
                event="cimd_application_org_changed",
                properties={
                    "cimd_url": app.client_id,
                    "app_id": str(app.pk),
                    "old_organization_id": str(old_org_id) if old_org_id else None,
                    "new_organization_id": str(new_org_id) if new_org_id else None,
                },
            )

    return app


def _register_partner_if_declared(
    app: OAuthApplication, metadata: CIMDMetadataDocument, *, register_provisioning: bool
) -> None:
    """Opt a CIMD client into provisioning when its own document asks for it.

    Both conditions are required. ``register_provisioning`` says the caller is the registration
    endpoint, and the declaration says the client wants this, which is the part a stranger
    cannot supply. Kept next to the fetch because this is the only point where the document and
    the row it was written to are both in hand: nothing on the app records what the document
    declared, so a caller further out would have to take the request's word for it.

    Already-registered partners are left alone, so re-registering can neither reinstate a
    partner an admin deactivated nor re-apply the defaults over its current config. The check
    here only saves the lock; ``apply_provisioning_defaults`` repeats it on the locked row,
    which is what settles a registration racing an admin promoting the same client.
    """
    if not register_provisioning or app.is_provisioning_partner:
        return
    if not _cimd_declares_provisioning(metadata):
        return
    apply_provisioning_defaults(app, metadata=metadata)
    app.refresh_from_db()


def fetch_and_upsert_cimd_application(
    url: str,
    capture_ph_event: CapturePhEvent = posthoganalytics.capture,
    *,
    allow_confidential: bool = False,
    register_provisioning: bool = False,
) -> OAuthApplication | None:
    """
    Fetch CIMD metadata and create or update the application.

    Uses a cache-based lock to coalesce concurrent calls for the same URL.
    Returns the created/updated app, or None if the lock couldn't be acquired
    (meaning another caller is already handling it).

    Used by both synchronous (new client) and asynchronous (stale refresh) paths.

    ``allow_confidential=True`` is for the explicit provisioning client-registration endpoint
    only: a client hitting that endpoint is opting in to being a provisioning partner in the
    same request, so its declared private_key_jwt is honored immediately rather than waiting
    for the next hourly refresh to notice ``is_provisioning_partner`` has since flipped. Every
    other caller leaves this False; an already-registered partner still promotes on refresh via
    its persisted ``is_provisioning_partner``, independent of this flag.

    ``register_provisioning=True`` marks the call the client-registration endpoint makes, which
    is the only place a CIMD client becomes a provisioning partner. The flag alone does not
    grant anything: the freshly fetched document also has to declare the opt-in, so the
    capabilities follow the client's published intent rather than whoever sent the request. The
    ordinary /authorize and background-refresh paths leave it False, so registration stays an
    explicit act at one endpoint instead of a side effect of any fetch. It also makes a document
    that fails model validation a ``CIMDValidationError`` rather than a kept row, so nothing is
    granted off metadata we could not store; see ``_update_cimd_application``.
    """
    if not oidc_signing_key_configured():
        raise CIMDSigningKeyMissingError()

    # Refused before the fetch so that PostHog sends no request to the host.
    if is_throwaway_host(url):
        capture_ph_event(
            distinct_id=url,
            event="cimd_throwaway_host_refused",
            properties={"cimd_url": url, "registering_partner": register_provisioning},
        )
        raise CIMDValidationError(THROWAWAY_HOST_MESSAGE)

    fetch_lock = _fetch_lock_key(url)
    if not cache.add(fetch_lock, True, timeout=CIMD_FETCH_TIMEOUT_SECONDS * 3):
        return None

    try:
        stored_redirect_uris = (
            OAuthApplication.objects.filter(client_id=url).values_list("redirect_uris", flat=True).first()
        )
        metadata, cache_ttl = fetch_cimd_metadata(url, frozenset((stored_redirect_uris or "").split()))
        # Read after the fetch, so the update compares against what a concurrent refresh wrote.
        app = OAuthApplication.objects.filter(client_id=url).first()
        if (app.redirect_uris if app else None) != stored_redirect_uris:
            # The redirect URIs exempted above came from a row that another writer has since changed.
            raise CIMDFetchError("The application changed while its metadata was fetched. Please try again.")
        cache.set(_cache_key(url), True, timeout=cache_ttl)
        if app:
            updated = _update_cimd_application(
                app,
                metadata,
                allow_confidential=allow_confidential,
                strict=register_provisioning,
                capture_ph_event=capture_ph_event,
            )
            logger.debug("cimd_app_updated", url=url, app_id=str(updated.pk))
            _register_partner_if_declared(updated, metadata, register_provisioning=register_provisioning)
            capture_ph_event(
                distinct_id=url,
                event="cimd_application_metadata_refreshed",
                properties={
                    "cimd_url": url,
                    "client_name": metadata.get("client_name"),
                    "app_id": str(updated.pk),
                    "cache_ttl": cache_ttl,
                    "is_verified": updated.organization_id is not None,
                    "organization_id": str(updated.organization_id) if updated.organization_id else None,
                },
            )
            return updated

        try:
            new_app = _create_cimd_application(
                url, metadata, allow_confidential=allow_confidential, capture_ph_event=capture_ph_event
            )
            logger.debug("cimd_app_created", url=url, app_id=str(new_app.pk), client_name=new_app.name)
            _register_partner_if_declared(new_app, metadata, register_provisioning=register_provisioning)
            capture_ph_event(
                distinct_id=url,
                event="cimd_application_created",
                properties={
                    "cimd_url": url,
                    "client_name": new_app.name,
                    "app_id": str(new_app.pk),
                    "redirect_uris_count": len(metadata.get("redirect_uris", [])),
                    "has_logo": bool(metadata.get("logo_uri")),
                    "cache_ttl": cache_ttl,
                    "is_verified": new_app.organization_id is not None,
                    "organization_id": str(new_app.organization_id) if new_app.organization_id else None,
                    "had_verification_token_attempt": bool(
                        metadata.get("posthog_verification_token")
                        or (isinstance(ns := metadata.get("com.posthog"), dict) and ns.get("verification_token"))
                    ),
                },
            )
            return new_app
        except (IntegrityError, ValidationError) as e:
            app = OAuthApplication.objects.filter(client_id=url).first()
            if app:
                logger.debug("cimd_app_race_resolved", url=url, app_id=str(app.pk))
                # The row a concurrent caller won the race with was written from this same
                # document, so the declaration in it still speaks for this client.
                _register_partner_if_declared(app, metadata, register_provisioning=register_provisioning)
                return app
            if isinstance(e, ValidationError):
                # Field names only: the messages can echo document values, and whoever calls
                # /authorize chooses which URL PostHog fetches.
                fields = sorted(getattr(e, "message_dict", {}) or {"document": []})
                raise CIMDValidationError(f"Metadata document was rejected: invalid {', '.join(fields)}") from e
            raise
    finally:
        cache.delete(fetch_lock)


@shared_task(ignore_result=True, time_limit=30)
def refresh_cimd_metadata_task(url: str) -> None:
    """Celery task wrapper: refresh CIMD metadata in the background."""
    try:
        with ph_scoped_capture() as capture_ph_event:
            fetch_and_upsert_cimd_application(url, capture_ph_event=capture_ph_event)
    except (CIMDValidationError, CIMDFetchError) as e:
        # A non-compliant document or an unreachable partner endpoint is expected here — the URL and its
        # host belong to a third party we do not control. Log for observability, don't surface as an error.
        logger.warning("cimd_background_refresh_failed", url=url, error=str(e))


def get_or_create_cimd_application(url: str) -> OAuthApplication:
    """
    Resolve a CIMD URL to an OAuthApplication.

    - Cache fresh + app exists: return immediately
    - App exists + cache stale: return stale app, refresh in background
    - No app: fetch synchronously (must have the app before proceeding)
    """
    # Existing client: check cache freshness and if not fresh, fire refresh in the background, returning existing app immediately
    if app := OAuthApplication.objects.filter(client_id=url).first():
        enqueue_cimd_refresh_if_stale(url)
        return app

    # New client: synchronous fetch
    if app := fetch_and_upsert_cimd_application(url):
        return app

    # Lock was held — another request is already creating this app.
    # Poll the DB until it appears or we give up.
    for _ in range(CIMD_FETCH_TIMEOUT_SECONDS + 1):
        time.sleep(1)
        app = OAuthApplication.objects.filter(client_id=url).first()
        if app:
            return app

    raise CIMDFetchError(f"Another request is already registering this client ({url}). Please try again.")


def enqueue_cimd_refresh_if_stale(url: str) -> None:
    """Fire a background metadata refresh if the cached document has gone stale.

    Single source of the freshness check, used both by get_or_create_cimd_application
    and by callers that resolve an existing CIMD app via a direct lookup (the agentic
    provisioning auth path) so document changes are picked up on the same TTL, instead
    of freezing the app's scopes and config at first registration.
    """
    if cache.get(_cache_key(url)):
        return
    # One pending refresh per URL: staleness is checked before any client authentication,
    # so without this an unauthenticated burst against a public client_id would enqueue a
    # task per request, each repeating the outbound fetch and database upsert.
    if not cache.add(f"{_cache_key(url)}:refresh-pending", True, timeout=CIMD_REFRESH_PENDING_TTL_SECONDS):
        return
    refresh_cimd_metadata_task.delay(url)


def _cimd_provisioning_defaults_for(app: OAuthApplication, *, active: bool) -> "ProvisioningConfig":
    """The config a CIMD app gets when it registers itself, layered over whatever it already has.

    Nothing here touches client authentication: that is derived from the client's own metadata
    document by _resolve_client_authentication, so a CIMD partner is public or private_key_jwt
    according to what it publishes.

    Deliberately narrow. Creating accounts and provisioning resources is the whole point of
    self-serve registration, so those are turned on; no other capability is, because a partner
    that vouched for itself by publishing a document is not the same as one PostHog decided to
    trust. Deep links and skipped consent are granted by an admin or not at all.

    No rate limits are written here: budgets are derived per request from the partner's tier
    (auth method x verification), so registration and verification change what the partner
    gets without persisting anything an admin override could collide with.

    Layered rather than replacing the config wholesale, so an admin who granted a capability
    before the app first registered does not have it silently dropped here. For the ordinary
    case - a brand new self-registered client - the existing config is empty and the two are
    the same thing.

    ``active`` is False while the partner waits on its review, so the capabilities are in place
    for the moment the review accepts it, and nothing is usable before then.
    """
    return app.provisioning.model_copy(
        update={"active": active, "can_create_accounts": True, "can_provision_resources": True}
    )


def apply_provisioning_defaults(
    app: OAuthApplication, *, metadata: CIMDMetadataDocument | None = None
) -> OAuthApplication:
    """Opt a CIMD app into provisioning with the self-serve defaults, and persist them.

    Only ever promotes a client that is not a partner yet, and respects the `disabled` kill
    switch: an app that is either already registered or explicitly disabled comes back untouched,
    rather than having the defaults laid over the config it has now.

    Both of those are decided on the locked row, not the caller's. Registration runs after a
    network fetch of the metadata document, so the copy it hands in can be seconds or minutes
    old, and an admin can promote and restrict the client inside that window. Deciding from the
    stale copy would write back a capability - or a cleared kill switch - that the admin revoked
    while the fetch was in flight.

    Promotion to confidential happens in the same write. A partner that publishes a key set has
    to present an assertion, and the bare-client_id path stays open to a public app, so an app
    that is a partner but still public would accept an unauthenticated caller acting as that
    partner. The locked row supplies the key set, since a stale in-memory copy could promote an
    app whose document no longer publishes one.

    Where a review is required, the partner is promoted inactive with a pending review, and the
    review workflow starts once the promotion commits. An admin who activated the app before it
    registered has already vouched for it, so that app skips the review.
    """
    needs_review = False
    with transaction.atomic():
        current = OAuthApplication.objects.select_for_update().get(pk=app.pk)
        app._provisioning_config = current._provisioning_config
        if current.is_provisioning_partner:
            # Registered since the caller read the row, so this is no longer the promotion it
            # looked like then, and the defaults would land on top of a config an admin set.
            app.is_provisioning_partner = True
            return app
        if app.provisioning.disabled:
            return app
        needs_review = review_required() and not app.provisioning.active
        app.is_provisioning_partner = True
        app.provisioning = _cimd_provisioning_defaults_for(app, active=not needs_review)
        updated_fields = ["is_provisioning_partner", "_provisioning_config"]
        if current.jwks_uri:
            app.jwks_uri = current.jwks_uri
            app.client_type = AbstractApplication.CLIENT_CONFIDENTIAL
            updated_fields.append("client_type")
        app.save(update_fields=updated_fields)
        if needs_review:
            open_review(
                app,
                domain=registrable_domain(app.client_id),
                metadata_document=cast(dict[str, object], metadata) if metadata is not None else None,
            )
            application_id = str(app.pk)
            transaction.on_commit(lambda: start_review(application_id))

    # A partner appearing without an admin creating it is the event worth watching for abuse.
    # Only the promotion reaches here, so it fires on the transition and nowhere else.
    posthoganalytics.capture(
        distinct_id=app.client_id,
        event="cimd_provisioning_partner_registered",
        properties={
            "cimd_url": app.client_id,
            "client_name": app.name,
            "app_id": str(app.pk),
            "partner_tier": app.partner_tier,
            "is_verified": app.organization_id is not None,
            "organization_id": str(app.organization_id) if app.organization_id else None,
            "under_review": needs_review,
        },
    )
    return app
