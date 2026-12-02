import time
import base64
import hashlib
import secrets
import dataclasses
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from urllib.parse import urlparse

from django.db import transaction

import httpx
import structlog
import tldextract

from posthog.dataclasses import frozen
from posthog.egress.slack.observability import record_slack_api_response, slack_endpoint_from_url
from posthog.security.pinned_httpx import pinned_client
from posthog.security.pinned_requests import SSRFBlockedError
from posthog.security.url_validation import is_url_allowed

from .models import MCPServerInstallation, MCPServerTemplate, TemplateOAuthCredentials
from .oauth_credentials import (
    SUPPORTED_OAUTH_CREDENTIAL_SOURCES,
    resolve_oauth_credentials_source,
    validate_oauth_credentials_source_metadata,
)
from .url_policy import mcp_url_origin, resolve_mcp_url_policy

logger = structlog.get_logger(__name__)

TIMEOUT = 10
MAX_OAUTH_RESPONSE_BYTES = 1024 * 1024
SUPPORTED_TOKEN_ENDPOINT_AUTH_METHODS = ("none", "client_secret_post", "client_secret_basic")
DEFAULT_CONFIDENTIAL_TOKEN_ENDPOINT_AUTH_METHOD = "client_secret_basic"
# Shared template clients are set up for client_secret_post. Some providers, such as HubSpot, reject HTTP Basic.
SHARED_TEMPLATE_DEFAULT_TOKEN_ENDPOINT_AUTH_METHOD = "client_secret_post"
TOKEN_REFRESH_REJECTION_ERRORS = frozenset({"invalid_client", "invalid_grant"})


class OAuthTokenExchangeError(Exception):
    pass


class OAuthAuthorizeURLError(Exception):
    pass


class OAuthMetadataValidationError(ValueError):
    """Discovered OAuth metadata fails a safety check. The message is safe to show to the user."""


class DCRRegistrationRejectedError(Exception):
    """The authorization server rejected the Dynamic Client Registration request.

    Carries a short, provider-supplied message that is safe to show the user.
    """

    def __init__(self, provider_message: str) -> None:
        super().__init__(provider_message)
        self.provider_message = provider_message


def _validate_url(url: str) -> None:
    allowed, reason = is_url_allowed(url)
    if not allowed:
        raise SSRFBlockedError(f"URL blocked by SSRF protection: {reason} ({url})")


def _oauth_client(url: str) -> httpx.Client:
    verdict = resolve_mcp_url_policy(url, None)
    if not verdict.allowed:
        raise SSRFBlockedError(f"URL blocked by SSRF protection: {verdict.reason}")
    return pinned_client(
        url,
        verdict.pinned_ips,
        timeout=TIMEOUT,
        total_timeout=TIMEOUT,
        max_response_bytes=MAX_OAUTH_RESPONSE_BYTES,
        follow_redirects=True,
        max_redirects=3,
    )


def _canonical_origin(url: str) -> str | None:
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return None

    if not parsed.scheme or not parsed.hostname or parsed.username or parsed.password:
        return None

    scheme = parsed.scheme.lower()
    hostname = parsed.hostname.lower()
    default_port = (scheme == "https" and port == 443) or (scheme == "http" and port == 80)
    netloc = hostname if port is None or default_port else f"{hostname}:{port}"
    return f"{scheme}://{netloc}"


def _validate_resource_bound_to_server(resource: object, server_url: str) -> str:
    if not isinstance(resource, str) or not resource:
        raise ValueError("OAuth protected resource metadata resource must be a non-empty string")

    parsed_resource = urlparse(resource)
    if not parsed_resource.scheme or not parsed_resource.netloc:
        raise ValueError("OAuth protected resource metadata resource is not an absolute URL")
    if parsed_resource.fragment:
        raise ValueError("OAuth protected resource metadata resource must not include a fragment")

    resource_origin = _canonical_origin(resource)
    server_origin = _canonical_origin(server_url)
    if not resource_origin or not server_origin or resource_origin != server_origin:
        logger.warning(
            "OAuth protected resource metadata resource is not bound to MCP server",
            server_url=mcp_url_origin(server_url),
            resource=resource,
        )
        raise ValueError("OAuth protected resource metadata resource is not bound to MCP server")

    return resource


def _as_string_list(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [item for item in value if isinstance(item, str)]


def requested_oauth_scopes(metadata: dict, scope_allowlist: Sequence[str] | None = None) -> list[str]:
    """Return the exact scopes we should request from this provider."""
    resource_scopes = _as_string_list(metadata.get("resource_scopes_supported"))
    advertised_scopes = resource_scopes or _as_string_list(metadata.get("scopes_supported"))
    if scope_allowlist is None:
        return advertised_scopes

    allowed_scopes = list(dict.fromkeys(scope_allowlist))
    if not allowed_scopes:
        raise ValueError("OAuth scope allowlist does not contain any scopes")
    if not advertised_scopes:
        return allowed_scopes

    advertised = set(advertised_scopes)
    requested_scopes = [scope for scope in allowed_scopes if scope in advertised]
    if not requested_scopes:
        raise ValueError("OAuth scope allowlist does not match any provider-supported scopes")
    return requested_scopes


def requested_oauth_grant_types(metadata: dict) -> list[str]:
    grant_types = ["authorization_code"]
    supported_grants = _as_string_list(metadata.get("grant_types_supported"))
    if "refresh_token" in supported_grants:
        grant_types.append("refresh_token")
    return grant_types


def select_token_endpoint_auth_method(
    metadata: dict,
    *,
    has_client_secret: bool = False,
    confidential_default: str = DEFAULT_CONFIDENTIAL_TOKEN_ENDPOINT_AUTH_METHOD,
) -> str:
    """Pick the token endpoint auth method we can actually use.

    Prefer public PKCE clients when the provider allows them. Otherwise use a
    client-secret method we support, keeping the registered method with the
    per-installation DCR credentials for token exchange and refresh.
    """
    supported_methods = _as_string_list(metadata.get("token_endpoint_auth_methods_supported"))
    preferred_methods = (
        ("client_secret_post", "client_secret_basic", "none")
        if has_client_secret
        else SUPPORTED_TOKEN_ENDPOINT_AUTH_METHODS
    )
    if not supported_methods:
        return confidential_default if has_client_secret else "none"
    for method in preferred_methods:
        if method in supported_methods:
            return method

    raise ValueError(f"Unsupported token_endpoint_auth_methods_supported: {', '.join(supported_methods)}")


def oauth_resource(metadata: dict) -> str:
    resource = metadata.get("resource")
    return resource if isinstance(resource, str) else ""


def _fetch_auth_server_metadata(auth_server_url: str) -> dict:
    # MCP Authorization §2.3 mandates this exact ordered chain of well-known URLs.
    # https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization#authorization-server-metadata-discovery
    parsed = urlparse(auth_server_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    has_path = parsed.path and parsed.path != "/"
    path = parsed.path.rstrip("/") if has_path else ""

    if path:
        candidates = [
            f"{origin}/.well-known/oauth-authorization-server{path}",
            f"{origin}/.well-known/openid-configuration{path}",
            f"{origin}{path}/.well-known/openid-configuration",
        ]
    else:
        candidates = [
            f"{origin}/.well-known/oauth-authorization-server",
            f"{origin}/.well-known/openid-configuration",
        ]

    # Only fall back on "endpoint not implemented" — transient errors must surface as-is.
    FALLBACK_STATUSES = {404, 405}
    last_exc: Exception = RuntimeError("no discovery candidates were attempted")
    for metadata_url in candidates:
        _validate_url(metadata_url)
        with _oauth_client(metadata_url) as client:
            metadata_resp = client.get(metadata_url, timeout=TIMEOUT)
        if metadata_resp.status_code in FALLBACK_STATUSES:
            last_exc = httpx.HTTPStatusError(
                "Metadata endpoint unavailable", request=metadata_resp.request, response=metadata_resp
            )
            continue
        metadata_resp.raise_for_status()
        metadata = metadata_resp.json()
        for field in ("authorization_endpoint", "token_endpoint"):
            if field not in metadata:
                raise ValueError(f"Missing required field '{field}' in authorization server metadata")
        if metadata_url != candidates[0]:
            logger.info(
                "OAuth auth-server metadata discovered via fallback URL",
                auth_server_url=mcp_url_origin(auth_server_url),
                tried_url=mcp_url_origin(metadata_url),
            )
        return metadata

    raise last_exc


# When the origin declares a cross-origin issuer (e.g. Atlassian → Cloudflare),
# cross-validate by fetching from the declared issuer's own well-known URL.
def _cross_validate_issuer(declared_issuer: str) -> dict:
    metadata = _fetch_auth_server_metadata(declared_issuer)
    if metadata.get("issuer", "").rstrip("/") != declared_issuer.rstrip("/"):
        logger.warning(
            "OAuth issuer mismatch during cross-validation",
            declared_issuer=declared_issuer,
            metadata_issuer=metadata.get("issuer", ""),
        )
        raise ValueError("Issuer mismatch in authorization server metadata")
    return metadata


def _resolve_issuer(metadata: dict, expected_issuer: str) -> dict:
    """Cross-validate if the metadata declares a different issuer, otherwise default it."""
    declared_issuer = metadata.get("issuer", "").rstrip("/")
    if declared_issuer and declared_issuer != expected_issuer.rstrip("/"):
        return _cross_validate_issuer(declared_issuer)
    metadata.setdefault("issuer", expected_issuer)
    return metadata


def oauth_response_issuer_problem(expected_issuer: str, required: bool, response_issuers: list[str]) -> str | None:
    if not response_issuers:
        return "missing_issuer" if required else None
    if not expected_issuer or response_issuers != [expected_issuer]:
        return "issuer_mismatch"
    return None


def _registrable_domain(hostname: str) -> str | None:
    """Return the eTLD+1 (registrable domain) for a hostname, e.g. `auth.example.co.uk` -> `example.co.uk`."""
    extracted = tldextract.extract(hostname)
    if not extracted.domain or not extracted.suffix:
        return None
    return f"{extracted.domain}.{extracted.suffix}".lower()


# Providers whose own metadata puts OAuth endpoints on a second registrable domain.
# Discovery fetches issuer metadata from the issuer origin, so an attacker cannot claim these issuers.
_TRUSTED_ISSUER_ENDPOINT_DOMAINS: dict[str, frozenset[str]] = {
    # Google: issuer on accounts.google.com, token_endpoint on oauth2.googleapis.com.
    "google.com": frozenset({"googleapis.com"}),
}


_GOOGLE_ISSUER = "https://accounts.google.com"
# Google returns a refresh token only for an offline grant, and only when the user sees the consent screen.
_GOOGLE_AUTHORIZE_PARAMS = {"access_type": "offline", "prompt": "consent"}


def provider_authorize_params(metadata: dict) -> dict[str, str]:
    """Return extra authorize parameters for a verified provider, or an empty dict for any other issuer."""
    issuer = (metadata.get("issuer") or "").rstrip("/")
    endpoint = urlparse(metadata.get("authorization_endpoint") or "")
    if issuer == _GOOGLE_ISSUER and endpoint.scheme == "https" and endpoint.hostname == "accounts.google.com":
        return dict(_GOOGLE_AUTHORIZE_PARAMS)
    return {}


def _validate_endpoints_bound_to_issuer(metadata: dict) -> None:
    """Reject metadata where OAuth endpoints live on an unrelated registrable domain from the issuer.

    Without this, a malicious metadata source can mix endpoints from a real
    provider with an attacker-controlled token_endpoint, exfiltrating
    authorization codes, PKCE verifiers, and DCR-minted client_secrets while
    the user authorizes against the legitimate provider.

    Many auth setups (Keycloak, Auth0, Okta, and apps that delegate auth
    to a dedicated subdomain) publish the issuer on one subdomain and the
    actual OAuth endpoints on a sibling subdomain — e.g. issuer at
    `mcp.example.com/oauth` with endpoints on `auth.example.com`.
    """
    issuer = (metadata.get("issuer") or "").rstrip("/")
    if not issuer:
        raise OAuthMetadataValidationError("OAuth metadata is missing issuer")

    parsed_issuer = urlparse(issuer)
    if not parsed_issuer.scheme or not parsed_issuer.netloc:
        raise OAuthMetadataValidationError("OAuth metadata issuer is not an absolute URL")

    issuer_domain = _registrable_domain(parsed_issuer.hostname or "")
    if issuer_domain is None:
        raise OAuthMetadataValidationError("OAuth metadata issuer has no registrable domain")

    allowed_domains = {issuer_domain} | _TRUSTED_ISSUER_ENDPOINT_DOMAINS.get(issuer_domain, frozenset())
    for field in ("authorization_endpoint", "token_endpoint", "registration_endpoint"):
        url = metadata.get(field)
        if not url:
            continue
        parsed = urlparse(url)
        if parsed.scheme != parsed_issuer.scheme:
            logger.warning(
                "OAuth endpoint scheme does not match issuer",
                issuer=issuer,
                field=field,
                endpoint=url,
            )
            raise OAuthMetadataValidationError(f"OAuth endpoint '{field}' scheme does not match issuer")
        endpoint_domain = _registrable_domain(parsed.hostname or "")
        if endpoint_domain not in allowed_domains:
            logger.warning(
                "OAuth endpoint registrable domain does not match issuer",
                issuer=issuer,
                field=field,
                endpoint=url,
                issuer_domain=issuer_domain,
                endpoint_domain=endpoint_domain,
            )
            raise OAuthMetadataValidationError(f"OAuth endpoint '{field}' is on an unrelated domain from issuer")


def discover_oauth_metadata(server_url: str) -> dict:
    parsed_server = urlparse(server_url)
    origin = f"{parsed_server.scheme}://{parsed_server.netloc}"
    path = parsed_server.path.rstrip("/")

    # Step 1: Try RFC 9728 Protected Resource Metadata to find the authorization server
    resource_url = f"{origin}/.well-known/oauth-protected-resource{path}"
    _validate_url(resource_url)
    with _oauth_client(resource_url) as client:
        resource_resp = client.get(resource_url, timeout=TIMEOUT)
    if resource_resp.status_code == 404 and path:
        fallback_url = f"{origin}/.well-known/oauth-protected-resource"
        _validate_url(fallback_url)
        with _oauth_client(fallback_url) as client:
            resource_resp = client.get(fallback_url, timeout=TIMEOUT)

    if resource_resp.is_success:
        resource_data = resource_resp.json()
        bound_resource = None
        if "resource" in resource_data:
            bound_resource = _validate_resource_bound_to_server(resource_data["resource"], server_url)
        auth_servers = resource_data.get("authorization_servers", [])
        if auth_servers:
            auth_server_url = auth_servers[0]
            metadata = _resolve_issuer(_fetch_auth_server_metadata(auth_server_url), auth_server_url)
            if bound_resource:
                metadata["resource"] = bound_resource
            if "scopes_supported" in resource_data:
                metadata["resource_scopes_supported"] = resource_data["scopes_supported"]
            # Carry scopes from the protected resource metadata when the auth
            # server metadata doesn't declare them (e.g. Asana).
            if "scopes_supported" not in metadata and "scopes_supported" in resource_data:
                metadata["scopes_supported"] = resource_data["scopes_supported"]
            _validate_endpoints_bound_to_issuer(metadata)
            return metadata

    # Step 2: Fall back to fetching authorization server metadata directly from the origin.
    # Many MCP servers (e.g. Linear) serve /.well-known/oauth-authorization-server
    # without implementing the protected resource metadata endpoint.
    logger.info(
        "RFC 9728 protected resource metadata not available, falling back to direct discovery",
        server_url=mcp_url_origin(server_url),
    )
    metadata = _resolve_issuer(_fetch_auth_server_metadata(origin), origin)
    _validate_endpoints_bound_to_issuer(metadata)
    return metadata


@dataclass(frozen=True)
class DcrClientRegistration:
    client_id: str
    client_secret: str | None = dataclasses.field(repr=False)
    token_endpoint_auth_method: str


def _describe_dcr_rejection(resp: httpx.Response) -> str:
    """Build a short, user-safe message from an RFC 7591 error response."""
    try:
        body = resp.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        description = body.get("error_description")
        code = body.get("error")
        parts = [str(p).strip() for p in (code, description) if isinstance(p, str) and p.strip()]
        if parts:
            return f"The server rejected registration: {'. '.join(parts)}"[:300]
    text = (resp.text or "").strip()
    if text:
        return f"The server rejected registration (HTTP {resp.status_code}): {text}"[:300]
    return f"The server rejected registration (HTTP {resp.status_code})."


def register_dcr_client(
    metadata: dict, redirect_uri: str, scope_allowlist: Sequence[str] | None = None
) -> DcrClientRegistration:
    """Run RFC 7591 Dynamic Client Registration.

    Some servers (e.g. Supabase) register a confidential client even when we
    ask for a public one, so the auth method is persisted with the minted
    client.
    """
    registration_endpoint = metadata.get("registration_endpoint")
    if not registration_endpoint:
        raise ValueError("Authorization server does not support Dynamic Client Registration")

    token_endpoint_auth_method = select_token_endpoint_auth_method(metadata)
    payload: dict[str, object] = {
        # Keep the name plain. Some strict RFC 7591 servers reject a client_name
        # with parentheses, or one that starts with "posthog", and fail
        # registration before authorization.
        "client_name": "MCP Store by PostHog",
        "redirect_uris": [redirect_uri],
        "grant_types": requested_oauth_grant_types(metadata),
        "response_types": ["code"],
        "token_endpoint_auth_method": token_endpoint_auth_method,
    }
    if scopes := requested_oauth_scopes(metadata, scope_allowlist):
        payload["scope"] = " ".join(scopes)

    _validate_url(registration_endpoint)
    with _oauth_client(registration_endpoint) as client:
        resp = client.post(registration_endpoint, json=payload, timeout=TIMEOUT, follow_redirects=False)
    if 300 <= resp.status_code < 400:
        raise ValueError("Dynamic Client Registration endpoint redirected")
    if not resp.is_success:
        logger.error(
            "DCR registration request rejected",
            status=resp.status_code,
            body=resp.text[:500],
            registration_endpoint=registration_endpoint,
        )
        raise DCRRegistrationRejectedError(_describe_dcr_rejection(resp))
    data = resp.json()

    client_id = data.get("client_id")
    if not client_id:
        raise ValueError("No client_id in DCR response")

    returned_secret = data.get("client_secret") or ""
    returned_auth_method_value = data.get("token_endpoint_auth_method")
    if isinstance(returned_auth_method_value, str) and returned_auth_method_value:
        returned_auth_method = returned_auth_method_value
    elif returned_secret and token_endpoint_auth_method == "none":
        returned_auth_method = DEFAULT_CONFIDENTIAL_TOKEN_ENDPOINT_AUTH_METHOD
    else:
        returned_auth_method = token_endpoint_auth_method
    if returned_auth_method not in SUPPORTED_TOKEN_ENDPOINT_AUTH_METHODS:
        raise ValueError(f"Unsupported token_endpoint_auth_method from DCR response: {returned_auth_method}")
    if returned_auth_method != "none" and not returned_secret:
        raise ValueError("DCR response registered a confidential client without client_secret")
    client_secret = returned_secret if returned_secret and returned_auth_method != "none" else None

    return DcrClientRegistration(
        client_id=client_id,
        client_secret=client_secret,
        token_endpoint_auth_method=returned_auth_method,
    )


@frozen
class PkcePair:
    code_verifier: str = dataclasses.field(repr=False)
    code_challenge: str


def generate_pkce() -> PkcePair:
    code_verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return PkcePair(code_verifier=code_verifier, code_challenge=code_challenge)


def is_token_expiring(sensitive: dict) -> bool:
    try:
        retrieved_at = float((sensitive or {}).get("token_retrieved_at", 0))
        expires_in = float((sensitive or {}).get("expires_in", 0))
    except (TypeError, ValueError):
        return False
    if not retrieved_at or not expires_in:
        return False
    return time.time() > retrieved_at + (expires_in / 2)


class TokenRefreshError(Exception):
    pass


class TokenRefreshRejectedError(TokenRefreshError):
    """The provider refused the grant, or there is nothing to refresh with.

    Separate from its transient parent because only this one is worth making the user
    reconnect over: retrying it never succeeds.
    """


def _credential_auth_method(
    credentials: Mapping[str, object],
    auth_method_key: str,
    client_secret: str | None,
    metadata: dict,
    confidential_default: str = DEFAULT_CONFIDENTIAL_TOKEN_ENDPOINT_AUTH_METHOD,
) -> str:
    method = credentials.get(auth_method_key)
    if isinstance(method, str) and method in SUPPORTED_TOKEN_ENDPOINT_AUTH_METHODS:
        return method
    return select_token_endpoint_auth_method(
        metadata, has_client_secret=bool(client_secret), confidential_default=confidential_default
    )


@frozen
class InstallationOAuthContext:
    metadata: dict
    client_id: str
    client_secret: str | None = dataclasses.field(repr=False)
    token_endpoint_auth_method: str


def resolve_template_oauth_credentials(template: MCPServerTemplate) -> TemplateOAuthCredentials:
    if template.oauth_credentials_source:
        validate_oauth_credentials_source_metadata(template.oauth_credentials_source, template.oauth_metadata or {})
        credentials = resolve_oauth_credentials_source(template.oauth_credentials_source)
        if not credentials["client_id"] or not credentials["client_secret"]:
            raise ValueError(f"OAuth credential source '{template.oauth_credentials_source}' is not configured")
        return TemplateOAuthCredentials(
            client_id=credentials["client_id"],
            client_secret=credentials["client_secret"],
        )
    return TemplateOAuthCredentials(**(template.oauth_credentials or {}))


def resolve_installation_oauth_context(installation: MCPServerInstallation) -> InstallationOAuthContext:
    """Resolve the OAuth metadata + client credentials for an installation.

    Returns an ``InstallationOAuthContext``.
    Shared client secrets come from a template credential source or the template's
    encrypted credentials. User-added servers use the installation's encrypted state.

    Raises ``ValueError`` if the installation is missing required OAuth state.
    """
    sensitive = installation.sensitive_configuration or {}

    template = installation.template
    if template is not None:
        credentials = resolve_template_oauth_credentials(template)
        shared_client_id = credentials.get("client_id", "")
        if shared_client_id:
            # Shared-creds template: every installation authenticates with the
            # same client against the trusted metadata on the template.
            metadata = dict(template.oauth_metadata or {})
            if not metadata:
                raise ValueError("Template missing OAuth metadata")
            client_secret = credentials.get("client_secret") or None
            auth_method = _credential_auth_method(
                credentials,
                "token_endpoint_auth_method",
                client_secret,
                metadata,
                confidential_default=SHARED_TEMPLATE_DEFAULT_TOKEN_ENDPOINT_AUTH_METHOD,
            )
            return InstallationOAuthContext(
                metadata=metadata,
                client_id=shared_client_id,
                client_secret=client_secret,
                token_endpoint_auth_method=auth_method,
            )
        # DCR template: each installation ran discovery + DCR at install
        # time. Both the metadata and the minted client live on the
        # installation — the template is never written back to, so a
        # first-installer can't poison state for other users of the template.
        metadata = dict(installation.oauth_metadata or {})
        client_id = sensitive.get("dcr_client_id", "")
        client_secret = sensitive.get("dcr_client_secret") or None
        if not metadata or not client_id:
            raise ValueError("DCR template installation missing OAuth metadata or dcr_client_id")
        auth_method = _credential_auth_method(sensitive, "dcr_token_endpoint_auth_method", client_secret, metadata)
        return InstallationOAuthContext(
            metadata=metadata,
            client_id=client_id,
            client_secret=client_secret,
            token_endpoint_auth_method=auth_method,
        )

    metadata = dict(installation.oauth_metadata or {})
    client_id = sensitive.get("dcr_client_id", "")
    client_secret = sensitive.get("dcr_client_secret") or None
    if not metadata or not client_id:
        raise ValueError("Installation missing OAuth metadata or client_id")
    auth_method = _credential_auth_method(sensitive, "dcr_token_endpoint_auth_method", client_secret, metadata)
    return InstallationOAuthContext(
        metadata=metadata,
        client_id=client_id,
        client_secret=client_secret,
        token_endpoint_auth_method=auth_method,
    )


def _token_request_auth(
    form: dict[str, str],
    *,
    client_id: str,
    client_secret: str | None,
    token_endpoint_auth_method: str,
) -> tuple[dict[str, str], tuple[str, str] | None]:
    if token_endpoint_auth_method == "client_secret_basic":
        if not client_secret:
            raise ValueError("Missing client_secret for client_secret_basic token auth")
        return form, (client_id, client_secret)

    form["client_id"] = client_id
    if token_endpoint_auth_method == "client_secret_post":
        if not client_secret:
            raise ValueError("Missing client_secret for client_secret_post token auth")
        form["client_secret"] = client_secret
    return form, None


def _oauth_error_code(response: httpx.Response | None) -> str | None:
    if response is None:
        return None

    try:
        payload: object = response.json()
    except ValueError:
        return None

    if not isinstance(payload, dict):
        return None

    error_code = payload.get("error")
    return error_code if isinstance(error_code, str) else None


def refresh_oauth_token(
    *,
    token_url: str,
    refresh_token: str,
    client_id: str,
    client_secret: str | None = None,
    token_endpoint_auth_method: str | None = None,
    resource: str = "",
    oauth_credentials_source: str = "",
) -> dict:
    data: dict[str, str] = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }
    if resource:
        data["resource"] = resource

    try:
        data, auth = _token_request_auth(
            data,
            client_id=client_id,
            client_secret=client_secret,
            token_endpoint_auth_method=token_endpoint_auth_method
            or (DEFAULT_CONFIDENTIAL_TOKEN_ENDPOINT_AUTH_METHOD if client_secret else "none"),
        )
    except ValueError as exc:
        raise TokenRefreshError(str(exc))

    try:
        _validate_url(token_url)
        with _oauth_client(token_url) as client:
            resp = client.post(
                token_url, data=data, auth=auth or httpx.USE_CLIENT_DEFAULT, timeout=TIMEOUT, follow_redirects=False
            )
        if oauth_credentials_source in SUPPORTED_OAUTH_CREDENTIAL_SOURCES:
            record_slack_api_response(
                resp,
                source="mcp_store_oauth",
                workspace_id=None,
                app_id=oauth_credentials_source,
                method="POST",
                endpoint=slack_endpoint_from_url(token_url),
            )
        if 300 <= resp.status_code < 400:
            raise TokenRefreshError("Token refresh endpoint redirected")
        resp.raise_for_status()
    except SSRFBlockedError:
        raise TokenRefreshError(f"Token refresh URL blocked by SSRF protection: {token_url}")
    except httpx.HTTPError as exc:
        failed_status_code = getattr(getattr(exc, "response", None), "status_code", None)
        oauth_error_code = _oauth_error_code(getattr(exc, "response", None))
        logger.warning(
            "OAuth token refresh request failed",
            token_url=token_url,
            status_code=failed_status_code,
            oauth_error_code=oauth_error_code,
        )
        if oauth_error_code in TOKEN_REFRESH_REJECTION_ERRORS:
            raise TokenRefreshRejectedError("Token refresh rejected by the provider") from exc
        raise TokenRefreshError("Token refresh request failed") from exc

    token_data = resp.json()
    if "access_token" not in token_data:
        logger.warning("OAuth token refresh response missing access_token", token_url=token_url)
        raise TokenRefreshError("Token refresh response missing access_token")

    return token_data


def _flag_needs_reauth(installation: MCPServerInstallation, *, rejected_refresh_token: str | None) -> None:
    """Record that only a new authorization can revive this credential.

    Everything that mounts or proxies an installation reads this flag, so it takes the
    connection out of agent runs and surfaces a reconnect prompt instead of leaving every
    call to 401 behind a UI that still reads as connected.

    ``rejected_refresh_token`` is the credential the provider turned down, and the row is
    only flagged while it is still the stored one. Nothing serializes refreshes, and
    ``is_token_expiring`` goes true for the whole second half of a token's life, so
    concurrent calls on one installation refresh together. A provider that rotates refresh
    tokens answers every loser of that race with a 4xx for a token the winner has already
    replaced. Flagging on that would take a working connection out of service, and writing
    this request's credentials back would destroy the ones the winner just stored.

    The re-read holds a row lock so the check cannot straddle a concurrent write.
    """
    with transaction.atomic():
        locked = MCPServerInstallation.objects.select_for_update().get(pk=installation.pk)
        sensitive = dict(locked.sensitive_configuration or {})
        if sensitive.get("needs_reauth"):
            return
        if sensitive.get("refresh_token") != rejected_refresh_token:
            logger.info(
                "Skipped reauth flag for an MCP installation refreshed by a concurrent request",
                installation_id=str(installation.id),
            )
            return
        sensitive["needs_reauth"] = True
        locked.sensitive_configuration = sensitive
        locked.save(update_fields=["sensitive_configuration", "updated_at"])

    installation.sensitive_configuration = sensitive
    logger.warning("Flagged MCP installation as needing reauthorization", installation_id=str(installation.id))


def refresh_installation_token(installation: MCPServerInstallation) -> dict:
    sensitive = installation.sensitive_configuration or {}
    refresh_token_value = sensitive.get("refresh_token")
    if not refresh_token_value:
        logger.warning("No refresh token available for installation", installation_id=str(installation.id))
        _flag_needs_reauth(installation, rejected_refresh_token=None)
        raise TokenRefreshRejectedError("No refresh token available")

    try:
        ctx = resolve_installation_oauth_context(installation)
    except ValueError as exc:
        raise TokenRefreshError(str(exc))

    token_url = ctx.metadata.get("token_endpoint", "")
    if not token_url:
        raise TokenRefreshError("Missing OAuth metadata for token refresh")

    try:
        token_data = refresh_oauth_token(
            token_url=token_url,
            refresh_token=refresh_token_value,
            client_id=ctx.client_id,
            client_secret=ctx.client_secret,
            token_endpoint_auth_method=ctx.token_endpoint_auth_method,
            resource=oauth_resource(ctx.metadata),
            oauth_credentials_source=installation.template.oauth_credentials_source if installation.template else "",
        )
    except TokenRefreshRejectedError:
        _flag_needs_reauth(installation, rejected_refresh_token=refresh_token_value)
        raise

    # Preserve non-token keys (dcr_client_id, dcr_client_secret, etc.) across refresh. A
    # working token clears any earlier rejection.
    updated: dict = dict(sensitive)
    updated.pop("needs_reauth", None)
    updated["access_token"] = token_data["access_token"]
    updated["token_retrieved_at"] = int(time.time())
    updated["refresh_token"] = token_data.get("refresh_token", refresh_token_value)
    if "expires_in" in token_data:
        updated["expires_in"] = token_data["expires_in"]

    installation.sensitive_configuration = updated
    installation.save(update_fields=["sensitive_configuration", "updated_at"])

    logger.info("OAuth token refreshed successfully", installation_id=str(installation.id))
    return updated


def _resolve_exchange_token_endpoint(metadata: dict, expected_token_endpoint: str) -> str:
    if not expected_token_endpoint:
        raise OAuthTokenExchangeError("OAuth authorization has no saved token endpoint")
    if metadata.get("token_endpoint") != expected_token_endpoint:
        raise OAuthTokenExchangeError("OAuth token endpoint changed during authorization")
    return expected_token_endpoint


def exchange_oauth_token(
    *,
    installation: MCPServerInstallation,
    code: str,
    pkce_verifier: str,
    redirect_uri: str,
    is_https: Callable[[str], bool],
    expected_token_endpoint: str,
) -> dict:
    """Exchange an authorization code for tokens using the installation's resolved client creds.

    Works for both template-backed installs with a shared client and user-added
    installs with per-user DCR credentials.
    """
    if not pkce_verifier:
        raise OAuthTokenExchangeError("Missing PKCE verifier")

    try:
        ctx = resolve_installation_oauth_context(installation)
    except ValueError as exc:
        raise OAuthTokenExchangeError(str(exc))

    token_endpoint = _resolve_exchange_token_endpoint(ctx.metadata, expected_token_endpoint)
    allowed, reason = is_url_allowed(token_endpoint)
    if not allowed:
        logger.warning("SSRF blocked token endpoint", url=token_endpoint, reason=reason)
        raise OAuthTokenExchangeError("Token endpoint blocked by security policy")

    if not is_https(token_endpoint):
        raise OAuthTokenExchangeError("Token endpoint must use HTTPS")

    form: dict[str, str] = {
        "code": code,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
        "code_verifier": pkce_verifier,
    }
    if resource := oauth_resource(ctx.metadata):
        form["resource"] = resource

    try:
        form, auth = _token_request_auth(
            form,
            client_id=ctx.client_id,
            client_secret=ctx.client_secret,
            token_endpoint_auth_method=ctx.token_endpoint_auth_method,
        )
    except ValueError as exc:
        raise OAuthTokenExchangeError(str(exc))

    with _oauth_client(token_endpoint) as client:
        token_response = client.post(
            token_endpoint, data=form, auth=auth or httpx.USE_CLIENT_DEFAULT, timeout=TIMEOUT, follow_redirects=False
        )
    oauth_credentials_source = installation.template.oauth_credentials_source if installation.template else ""
    if oauth_credentials_source in SUPPORTED_OAUTH_CREDENTIAL_SOURCES:
        record_slack_api_response(
            token_response,
            source="mcp_store_oauth",
            workspace_id=None,
            app_id=oauth_credentials_source,
            method="POST",
            endpoint=slack_endpoint_from_url(token_endpoint),
        )

    # RFC 6749 specifies 200, but some providers (e.g. Supabase) return 201.
    if 300 <= token_response.status_code < 400:
        raise OAuthTokenExchangeError("Token endpoint redirected")
    if not token_response.is_success:
        logger.error(
            "OAuth token exchange failed",
            status_code=token_response.status_code,
            error=token_response.text,
        )
        raise OAuthTokenExchangeError("Failed to exchange authorization code")

    return token_response.json()
