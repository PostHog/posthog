from collections.abc import Mapping
from typing import Literal

from posthog.credentials_service.callers import CredentialsCaller
from posthog.credentials_service.instance_settings import get_many_or_instance_settings

OAuthCredentialsSource = Literal["slack_app"]

_TRUSTED_OAUTH_METADATA_BY_SOURCE: dict[str, dict[str, str]] = {
    "slack_app": {
        "issuer": "https://mcp.slack.com",
        "authorization_endpoint": "https://slack.com/oauth/v2_user/authorize",
        # nosemgrep: vendor-api-hosts-go-through-egress -- trusted OAuth metadata to compare against, not a call; the MCP Store sends the exchange through its SSRF-pinned client and records it with record_slack_api_response
        "token_endpoint": "https://slack.com/api/oauth.v2.user.access",
    },
}

SUPPORTED_OAUTH_CREDENTIAL_SOURCES = frozenset(_TRUSTED_OAUTH_METADATA_BY_SOURCE)


def validate_oauth_credentials_source_metadata(source: str, metadata: Mapping[str, object]) -> None:
    trusted_metadata = _TRUSTED_OAUTH_METADATA_BY_SOURCE.get(source)
    if trusted_metadata is None:
        raise ValueError(f"Unknown OAuth credential source: {source}")
    if any(metadata.get(key) != value for key, value in trusted_metadata.items()):
        raise ValueError(f"OAuth metadata for credential source '{source}' does not match its trusted endpoints")


def resolve_oauth_credentials_source(source: str) -> dict[str, str]:
    if source not in SUPPORTED_OAUTH_CREDENTIAL_SOURCES:
        raise ValueError(f"Unknown OAuth credential source: {source}")

    credentials = get_many_or_instance_settings(
        ["SLACK_APP_CLIENT_ID", "SLACK_APP_CLIENT_SECRET"], CredentialsCaller.INTEGRATIONS
    )
    client_id = credentials.get("SLACK_APP_CLIENT_ID")
    client_secret = credentials.get("SLACK_APP_CLIENT_SECRET")
    return {
        "client_id": client_id if isinstance(client_id, str) else "",
        "client_secret": client_secret if isinstance(client_secret, str) else "",
    }


def oauth_credentials_source_is_configured(source: str) -> bool:
    if source not in SUPPORTED_OAUTH_CREDENTIAL_SOURCES:
        return False
    credentials = resolve_oauth_credentials_source(source)
    return bool(credentials["client_id"] and credentials["client_secret"])
