"""Send one signed call through the connector gateway router to a worker, for local development.

Usage, with both processes from the `connector_gateway` intent running:

    PYTHONPATH=. python services/connector-gateway/smoke.py

It reads `CONNECTOR_GATEWAY_URL` and `CONNECTOR_GATEWAY_JWT_SECRETS`. When they are unset it uses the local
development values from `bin/connector-gateway-dev-env`. The router needs a valid token for every call, so the
script mints one the way Django does, and sends a `source.validate` request with a signed body.

The router forwards only the actions of the contract, so there is no `health` call through it. To check that the
processes are up, use the readiness endpoints that the README lists.

A worker with no handler for the action answers with a decoded error. That still shows the whole path works:
token, body hash, routing and the contract.
"""

import os
import sys
import uuid
import datetime

import jwt
import pyarrow.flight as flight

from products.warehouse_sources.backend.facade.connector_gateway import (
    ACTIONS,
    HEADER_AUTHORIZATION,
    JWT_ALGORITHM,
    JWT_AUDIENCE,
    JWT_SECRETS_NAME,
    TOKEN_TTL_SECONDS,
    ConnectorAction,
    GatewayError,
    ResolvedConfig,
    SourceError,
    TeamContext,
    TransportError,
    build_request,
    decode_response,
    encode_request,
    parse_signing_keys,
    request_claims,
    routing_headers,
)

DEV_URL = "grpc://127.0.0.1:8815"
DEV_KEY = "local-dev-connector-gateway-jwt-secret"
CALL_TIMEOUT_SECONDS = 10


def _token(key: str, claims: dict[str, str | int]) -> str:
    exp = datetime.datetime.now(tz=datetime.UTC) + datetime.timedelta(seconds=TOKEN_TTL_SECONDS)
    return jwt.encode({**claims, "exp": exp, "aud": JWT_AUDIENCE}, key, algorithm=JWT_ALGORITHM)


def _call(client: flight.FlightClient, action: str, body: bytes, headers: dict[str, str]) -> bytes:
    encoded = [(name.encode(), value.encode()) for name, value in headers.items()]
    options = flight.FlightCallOptions(timeout=CALL_TIMEOUT_SECONDS, headers=encoded)  # type: ignore[arg-type]
    results = list(client.do_action(flight.Action(action, body), options))
    if not results:
        raise RuntimeError(f"{action} returned no result")
    return results[0].body.to_pybytes()


def _validate(client: flight.FlightClient, key: str) -> str:
    action = ConnectorAction.SOURCE_VALIDATE
    request = build_request(
        action=action,
        request_id=str(uuid.uuid4()),
        team=TeamContext(team_id=1, organization_id="local-dev", region="local"),
        config=ResolvedConfig(source_type="Postgres", job_inputs={}),
        args=ACTIONS[action].args_model(),
    )
    body = encode_request(request)
    headers = {
        HEADER_AUTHORIZATION: f"Bearer {_token(key, request_claims(request, body))}",
        **routing_headers(request),
    }
    response = decode_response(_call(client, action.value, body, headers))
    if response.ok:
        return "ok"
    return _describe(response.error)


def _describe(error: GatewayError | None) -> str:
    if isinstance(error, TransportError):
        return f"decoded error {error.kind}: {error.message}"
    if isinstance(error, SourceError):
        return f"decoded error {error.code}: {error.user_message}"
    if error is not None:
        return f"decoded {error.category} error"
    return "decoded error"


def main() -> int:
    url = os.environ.get("CONNECTOR_GATEWAY_URL") or DEV_URL
    key = parse_signing_keys(os.environ.get(JWT_SECRETS_NAME) or DEV_KEY)[0]
    client = flight.FlightClient(url)
    try:
        outcome = _validate(client, key)
    except (flight.FlightError, RuntimeError) as error:
        sys.stderr.write(f"source.validate call through {url} failed: {type(error).__name__}: {error}\n")
        return 1
    sys.stdout.write(f"source.validate call through {url}: {outcome}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
