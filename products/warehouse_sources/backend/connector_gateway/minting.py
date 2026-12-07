from datetime import timedelta

from posthog.jwt import PosthogJwtAudience
from posthog.scoped_service_jwt import ScopedServiceJwtPurpose

from products.warehouse_sources.backend.connector_gateway.contract import ActionRequest
from products.warehouse_sources.backend.connector_gateway.token import (
    JWT_SECRETS_NAME,
    TOKEN_TTL_SECONDS,
    request_claims,
)

# Django mints, the router and the worker verify. Disabled until `CONNECTOR_GATEWAY_JWT_SECRETS` is provisioned.
CONNECTOR_GATEWAY_PURPOSE = ScopedServiceJwtPurpose(
    audience=PosthogJwtAudience.CONNECTOR_GATEWAY,
    settings_name=JWT_SECRETS_NAME,
    default_ttl=timedelta(seconds=TOKEN_TTL_SECONDS),
)


class ConnectorGatewayNotConfigured(RuntimeError):
    pass


def mint_request_token(request: ActionRequest, body: bytes) -> str:
    """`body` must be the exact bytes sent, because the token pins their hash."""
    if not CONNECTOR_GATEWAY_PURPOSE.enabled():
        raise ConnectorGatewayNotConfigured(
            f"{JWT_SECRETS_NAME} is empty, so Django cannot sign connector gateway calls. Set it to the keys the "
            "gateway verifies with."
        )
    return CONNECTOR_GATEWAY_PURPOSE.mint(request_claims(request, body))
