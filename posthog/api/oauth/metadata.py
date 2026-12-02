"""Discovery documents for the OAuth authorization server.

Both documents describe one server, and a client reads whichever one its stack supports,
so they are built here rather than separately.
"""

from oauth2_provider.models import AbstractApplication

from posthog.agent_registration import (
    availability as agent_registration_availability,
    tokens as agent_registration_tokens,
)
from posthog.api import id_jag
from posthog.api.oauth.claims import OIDC_CLAIMS
from posthog.models.oauth import TokenEndpointAuthMethod
from posthog.scopes.oauth import AUTHORIZATION_SERVER_SCOPES_SUPPORTED, OAUTH_SCOPES_SUPPORTED
from posthog.workload_identity.token_exchange import TOKEN_EXCHANGE_GRANT_TYPE

type Document = dict[str, object]

# One manifest covers every region and self-hosted instance, so the endpoints it names come from
# the metadata an agent discovered rather than from the manifest itself.
AGENT_AUTH_SKILL_URL = "https://posthog.com/auth.md"

SUPPORTED_GRANT_TYPES = [
    "authorization_code",
    "refresh_token",
    id_jag.JWT_BEARER_GRANT_TYPE,
    TOKEN_EXCHANGE_GRANT_TYPE,
    AbstractApplication.GRANT_DEVICE_CODE,
]

# Every method a client can register under must appear here, or a client reads this
# document, picks a method we do not accept, and fails the token exchange.
SUPPORTED_TOKEN_ENDPOINT_AUTH_METHODS = [
    TokenEndpointAuthMethod.NONE.value,
    TokenEndpointAuthMethod.CLIENT_SECRET_POST.value,
    TokenEndpointAuthMethod.PRIVATE_KEY_JWT.value,
]

SERVICE_DOCUMENTATION = "https://posthog.com/docs/api"


def _shared_metadata(base_url: str) -> Document:
    return {
        "issuer": base_url,
        "authorization_endpoint": f"{base_url}/oauth/authorize/",
        "token_endpoint": f"{base_url}/oauth/token/",
        "device_authorization_endpoint": f"{base_url}/oauth/device-authorization/",
        "userinfo_endpoint": f"{base_url}/oauth/userinfo/",
        "revocation_endpoint": f"{base_url}/oauth/revoke/",
        "introspection_endpoint": f"{base_url}/oauth/introspect/",
        "registration_endpoint": f"{base_url}/oauth/register/",
        "jwks_uri": f"{base_url}/.well-known/jwks.json",
        # Excludes the scopes an OAuth client cannot obtain self-serve, including `*`.
        "scopes_supported": list(OAUTH_SCOPES_SUPPORTED),
        # Only the authorization code flow is implemented.
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": [
            *SUPPORTED_GRANT_TYPES,
            *(
                [agent_registration_tokens.CLAIM_GRANT_TYPE]
                if agent_registration_availability.registration_enabled()
                else []
            ),
        ],
        "token_endpoint_auth_methods_supported": SUPPORTED_TOKEN_ENDPOINT_AUTH_METHODS,
        # The `enforce_supported_code_challenge_method` constraint rejects `plain`.
        "code_challenge_methods_supported": ["S256"],
        "service_documentation": SERVICE_DOCUMENTATION,
    }


def openid_provider_metadata(base_url: str) -> Document:
    """OpenID Provider Metadata (OpenID Connect Discovery 1.0)."""
    return {
        **_shared_metadata(base_url),
        "subject_types_supported": ["public"],
        # The `enforce_rs256_algorithm` constraint on `OAuthApplication` rules out HS256.
        "id_token_signing_alg_values_supported": ["RS256"],
        "claims_supported": sorted(OIDC_CLAIMS),
    }


def _agent_auth_metadata(base_url: str) -> Document:
    """auth.md agent registration profile (https://workos.com/auth-md). Advertise only the flows this server
    accepts. The revocation receiver (`events_endpoint`) isn't built."""
    agent_auth: Document = {
        "skill": AGENT_AUTH_SKILL_URL,
        "identity_endpoint": f"{base_url}/oauth/token/",
        "identity_types_supported": ["identity_assertion"],
        "identity_assertion": {
            "assertion_types_supported": ["urn:ietf:params:oauth:token-type:id-jag"],
        },
    }
    if agent_registration_availability.registration_enabled():
        agent_auth["identity_types_supported"] = ["identity_assertion", "anonymous"]
        agent_auth["claim_endpoint"] = f"{base_url}/oauth/agent-claim/"
    return agent_auth


def authorization_server_metadata(base_url: str, region_info: Document | None = None) -> Document:
    """OAuth 2.0 Authorization Server Metadata (RFC 8414).

    `scopes_supported` here is the only discovery list that includes `AUTHORIZATION_SERVER_ONLY_SCOPES`
    (`ema_issuer:manage`). A client that offers automated EMA setup looks for that scope in this
    document before it shows the option to an admin.

    The OpenID discovery document and the protected resource metadata keep the plain
    `OAUTH_SCOPES_SUPPORTED`. MCP clients request every scope the protected resource metadata lists,
    so listing `ema_issuer:manage` there would put it in every MCP sign-in. A client that copies this
    list into `/authorize` gets an ordinary grant without the scope, because `requests_ema_issuer`
    only counts the scope requested alone or with identity scopes.
    """
    return {
        **_shared_metadata(base_url),
        "scopes_supported": list(AUTHORIZATION_SERVER_SCOPES_SUPPORTED),
        "authorization_grant_profiles_supported": [id_jag.ID_JAG_GRANT_PROFILE],
        # Client ID Metadata Document (draft-ietf-oauth-client-id-metadata-document-00)
        "client_id_metadata_document_supported": True,
        "agent_auth": _agent_auth_metadata(base_url),
        **(region_info or {}),
    }


def protected_resource_metadata(base_url: str) -> Document:
    """OAuth 2.0 Protected Resource Metadata (RFC 9728).

    Reached through the `WWW-Authenticate: Bearer resource_metadata=...` header on 401
    responses (see posthog/exceptions.py).
    """
    return {
        # Required by RFC 9728
        "resource": base_url,
        # The same PostHog instance is its own authorization server
        "authorization_servers": [base_url],
        "scopes_supported": list(OAUTH_SCOPES_SUPPORTED),
        "bearer_methods_supported": ["header"],
        "resource_documentation": SERVICE_DOCUMENTATION,
    }
