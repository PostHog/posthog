"""Send one `health` call through the connector gateway router to a worker, for local development.

Usage, with both processes from the `connector_gateway` intent running:

    PYTHONPATH=. python services/connector-gateway/smoke.py

It reads `CONNECTOR_GATEWAY_URL` and `CONNECTOR_GATEWAY_JWT_SECRETS`. When they are unset it uses the local
development values from `bin/connector-gateway-dev-env`. The router needs a valid token for every call, so the
script mints one for the `health` action the way Django does, then prints the worker's answer.
"""

import os
import sys
import uuid
import datetime

import jwt
import pyarrow.flight as flight

from products.warehouse_sources.backend.facade.connector_gateway import (
    HEADER_ACTION,
    HEADER_AUTHORIZATION,
    HEADER_REQUEST_ID,
    JWT_ALGORITHM,
    JWT_AUDIENCE,
    JWT_SECRETS_NAME,
    TOKEN_TTL_SECONDS,
    body_sha256,
    parse_signing_keys,
)

HEALTH_ACTION = "health"
DEV_URL = "grpc://127.0.0.1:8815"
DEV_KEY = "local-dev-connector-gateway-jwt-secret"
CALL_TIMEOUT_SECONDS = 10


def main() -> int:
    url = os.environ.get("CONNECTOR_GATEWAY_URL") or DEV_URL
    keys = parse_signing_keys(os.environ.get(JWT_SECRETS_NAME) or DEV_KEY)
    request_id = str(uuid.uuid4())
    token = jwt.encode(
        {
            "team_id": 1,
            "action": HEALTH_ACTION,
            "request_id": request_id,
            "body_sha256": body_sha256(b""),
            "exp": datetime.datetime.now(tz=datetime.UTC) + datetime.timedelta(seconds=TOKEN_TTL_SECONDS),
            "aud": JWT_AUDIENCE,
        },
        keys[0],
        algorithm=JWT_ALGORITHM,
    )
    options = flight.FlightCallOptions(
        timeout=CALL_TIMEOUT_SECONDS,
        headers=[
            (HEADER_AUTHORIZATION.encode(), f"Bearer {token}".encode()),
            (HEADER_ACTION.encode(), HEALTH_ACTION.encode()),
            (HEADER_REQUEST_ID.encode(), request_id.encode()),
        ],
    )
    client = flight.FlightClient(url)
    try:
        results = list(client.do_action(flight.Action(HEALTH_ACTION, b""), options))
    except flight.FlightError as error:
        sys.stderr.write(f"health call through {url} failed: {type(error).__name__}: {error}\n")
        return 1
    if not results:
        sys.stderr.write(f"health call through {url} returned no result\n")
        return 1
    sys.stdout.write(f"health call through {url}: {results[0].body.to_pybytes().decode()}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
