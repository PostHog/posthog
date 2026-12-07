import os
import re
import sys
import json
import time
import subprocess
from pathlib import Path
from typing import Any

import pytest

import jwt

from products.warehouse_sources.backend.connector_gateway.token import (
    JWT_ALGORITHM,
    JWT_AUDIENCE,
    InvalidToken,
    verify_request_token,
)

REPO_ROOT = Path(__file__).resolve().parents[5]
KEY = "test-connector-gateway-key"

# A fresh interpreter, so the setting comes from the environment through the normal settings modules and not
# from `override_settings`.
_MINT_SCRIPT = """
import json
import sys

from products.warehouse_sources.backend.connector_gateway.contract import (
    ActionRequest, ConnectorAction, ResolvedConfig, TeamContext, encode_request,
)
from products.warehouse_sources.backend.connector_gateway.minting import ConnectorGatewayNotConfigured, mint_request_token
from products.warehouse_sources.backend.connector_gateway.token import body_sha256, verify_request_token

request = ActionRequest(
    request_id="req-1",
    action=ConnectorAction.SOURCE_GET_SCHEMAS,
    team=TeamContext(team_id=7, organization_id="org-1", region="us", managed_warehouse_target=None),
    config=ResolvedConfig(source_type="Stripe", job_inputs={}, integrations=[], api_version=None),
    args={},
    deadline_seconds=10,
)
body = encode_request(request)
try:
    token = mint_request_token(request, body)
except ConnectorGatewayNotConfigured as error:
    print(json.dumps({"error": str(error)}))
    sys.exit(0)
claims = verify_request_token(token, sys.argv[1].split(","))
print(json.dumps({"team_id": claims.team_id, "body_matches": claims.body_sha256 == body_sha256(body)}))
"""


@pytest.mark.parametrize(
    "env_value, verification_keys, expected",
    [
        ("new-key", "new-key", {"team_id": 7, "body_matches": True}),
        # Rotation: the router and the worker trust both keys before Django signs with the new one.
        ("new-key, old-key", "old-key,new-key", {"team_id": 7, "body_matches": True}),
        (
            None,
            "new-key",
            {
                "error": "CONNECTOR_GATEWAY_JWT_SECRETS is empty, so Django cannot sign connector gateway calls. "
                "Set it to the keys the gateway verifies with."
            },
        ),
    ],
    ids=["one key", "rotation", "not provisioned"],
)
def test_django_mints_with_the_keys_from_the_environment(
    env_value: str | None, verification_keys: str, expected: dict[str, Any]
) -> None:
    env = {key: value for key, value in os.environ.items() if key != "CONNECTOR_GATEWAY_JWT_SECRETS"}
    env["DJANGO_SETTINGS_MODULE"] = "posthog.settings"
    if env_value is not None:
        env["CONNECTOR_GATEWAY_JWT_SECRETS"] = env_value

    completed = subprocess.run(
        [sys.executable, "-c", _MINT_SCRIPT, verification_keys],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert completed.returncode == 0, completed.stderr[-4000:]
    assert json.loads(completed.stdout.strip().splitlines()[-1]) == expected


def _token(*, algorithm: str = JWT_ALGORITHM, **claims: Any) -> str:
    values = {
        "team_id": 7,
        "action": "source.get_schemas",
        "request_id": "req-1",
        "body_sha256": "a" * 64,
        "exp": time.time() + 60,
        "aud": JWT_AUDIENCE,
    }
    payload = {key: value for key, value in {**values, **claims}.items() if value is not None}
    return jwt.encode(payload, KEY, algorithm=algorithm)


@pytest.mark.parametrize(
    "token_args, keys, reason",
    [
        ({"team_id": "7"}, [KEY], "claim 'team_id' must be an integer"),
        ({"team_id": True}, [KEY], "claim 'team_id' must be an integer"),
        ({"request_id": 12}, [KEY], "claim 'request_id' must be a string"),
        ({"exp": None}, [KEY], 'missing the "exp" claim'),
        ({"algorithm": "HS512"}, [KEY], "InvalidAlgorithmError"),
        ({}, [], "no verification keys"),
    ],
    ids=["team id as string", "team id as bool", "request id as int", "no expiry", "other algorithm", "no keys"],
)
def test_verify_rejects(token_args: dict[str, Any], keys: list[str], reason: str) -> None:
    # Minted here, not at collection, so an expired token cannot make a type check look like it passed.
    token = _token(**token_args)

    with pytest.raises(InvalidToken, match=re.escape(reason)):
        verify_request_token(token, keys)
