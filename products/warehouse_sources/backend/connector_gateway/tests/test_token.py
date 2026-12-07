import time
from typing import Any

import pytest

from django.test import override_settings

import jwt

from products.warehouse_sources.backend.connector_gateway.contract import (
    ActionRequest,
    ConnectorAction,
    ResolvedConfig,
    TeamContext,
    encode_request,
)
from products.warehouse_sources.backend.connector_gateway.minting import mint_request_token
from products.warehouse_sources.backend.connector_gateway.token import (
    JWT_ALGORITHM,
    JWT_AUDIENCE,
    InvalidToken,
    RequestClaims,
    body_sha256,
    verify_request_token,
)

KEY = "test-connector-gateway-key"


def _request() -> ActionRequest:
    return ActionRequest(
        request_id="req-1",
        action=ConnectorAction.SOURCE_GET_SCHEMAS,
        team=TeamContext(team_id=7, organization_id="org-1", region="us", managed_warehouse_target=None),
        config=ResolvedConfig(source_type="Stripe", job_inputs={}, integrations=[], api_version=None),
        args={},
        deadline_seconds=10,
    )


@pytest.mark.parametrize(
    "signing_keys, verification_keys",
    [
        ([KEY], [KEY]),
        # Rotation: the router and worker get the new key first, Django signs with it later.
        ([KEY], ["new-key", KEY]),
    ],
    ids=["one key", "rotation"],
)
def test_token_minted_by_django_verifies_without_django(signing_keys: list[str], verification_keys: list[str]) -> None:
    request = _request()
    body = encode_request(request)

    with override_settings(CONNECTOR_GATEWAY_JWT_SECRETS=signing_keys):
        token = mint_request_token(request, body)

    assert verify_request_token(token, verification_keys) == RequestClaims(
        team_id=7, action="source.get_schemas", request_id="req-1", body_sha256=body_sha256(body)
    )


def _token(**claims: Any) -> str:
    values = {
        "team_id": 7,
        "action": "source.get_schemas",
        "request_id": "req-1",
        "body_sha256": "a" * 64,
        "exp": time.time() + 60,
        "aud": JWT_AUDIENCE,
    }
    payload = {key: value for key, value in {**values, **claims}.items() if value is not None}
    return jwt.encode(payload, KEY, algorithm=JWT_ALGORITHM)


@pytest.mark.parametrize(
    "token, keys",
    [
        (_token(team_id="7"), [KEY]),
        (_token(team_id=True), [KEY]),
        (_token(request_id=12), [KEY]),
        (_token(exp=None), [KEY]),
        (jwt.encode({"team_id": 7, "aud": JWT_AUDIENCE, "exp": time.time() + 60}, KEY, algorithm="HS512"), [KEY]),
        (_token(), []),
    ],
    ids=["team id as string", "team id as bool", "request id as int", "no expiry", "other algorithm", "no keys"],
)
def test_verify_rejects(token: str, keys: list[str]) -> None:
    with pytest.raises(InvalidToken):
        verify_request_token(token, keys)
