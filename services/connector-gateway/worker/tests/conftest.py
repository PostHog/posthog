import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest

import jwt
from pyarrow import flight

from products.warehouse_sources.backend.facade.connector_gateway import (
    ACTIONS,
    HEADER_ACTION,
    HEADER_AUTHORIZATION,
    HEADER_REQUEST_ID,
    JWT_ALGORITHM,
    JWT_AUDIENCE,
    ActionRequest,
    ActionResponse,
    ConnectorAction,
    ResolvedConfig,
    TeamContext,
    decode_response,
    encode_request,
    request_claims,
)

from ..actions import ActionRegistry, Handler
from ..dispatch import InlineDispatcher
from ..server import ConnectorGatewayServer
from ..state import WorkerState

JWT_KEY = "test-connector-gateway-key"
ACTION = ConnectorAction.SOURCE_VALIDATE_CREDENTIALS


def build_request(**overrides: Any) -> ActionRequest:
    values: dict[str, Any] = {
        "request_id": "req-1",
        "action": ACTION,
        "team": TeamContext(team_id=7, organization_id="org-1", region="us", managed_warehouse_target=None),
        "config": ResolvedConfig(
            source_type="Postgres", job_inputs={"host": "db.example.com"}, integrations=[], api_version=None
        ),
        "args": {},
        "deadline_seconds": ACTIONS[overrides.get("action", ACTION)].timeout_seconds,
    }
    return ActionRequest(**{**values, **overrides})


def mint(claims: dict[str, Any], *, key: str = JWT_KEY, audience: str = JWT_AUDIENCE, ttl: float = 60) -> str:
    return jwt.encode({**claims, "exp": time.time() + ttl, "aud": audience}, key, algorithm=JWT_ALGORITHM)


def call_headers(request: ActionRequest, body: bytes, **claim_overrides: Any) -> dict[str, str]:
    token = mint({**request_claims(request, body), **claim_overrides})
    return {
        HEADER_AUTHORIZATION: f"Bearer {token}",
        HEADER_ACTION: str(request.action),
        HEADER_REQUEST_ID: request.request_id,
    }


@dataclass(frozen=True, kw_only=True, slots=True)
class Gateway:
    server: ConnectorGatewayServer
    state: WorkerState
    registry: ActionRegistry
    client: flight.FlightClient

    def call(self, action_type: str, body: bytes, headers: dict[str, str]) -> ActionResponse:
        options = flight.FlightCallOptions(headers=[(name.encode(), value.encode()) for name, value in headers.items()])
        results = list(self.client.do_action(flight.Action(action_type, body), options=options))
        assert len(results) == 1
        return decode_response(results[0].body.to_pybytes())

    def call_request(self, request: ActionRequest, **header_overrides: str) -> ActionResponse:
        body = encode_request(request)
        return self.call(str(request.action), body, {**call_headers(request, body), **header_overrides})


def start_gateway(handlers: dict[ConnectorAction, Handler], *, capacity: int = 4) -> Gateway:
    registry = ActionRegistry(handlers.items())
    state = WorkerState(capacity)
    server = ConnectorGatewayServer(
        "grpc://127.0.0.1:0", dispatcher=InlineDispatcher(registry), state=state, jwt_keys=["older-key", JWT_KEY]
    )
    state.mark_ready()
    client = flight.FlightClient(f"grpc://127.0.0.1:{server.port}")
    return Gateway(server=server, state=state, registry=registry, client=client)


@pytest.fixture
def handled() -> list[ActionRequest]:
    return []


@pytest.fixture
def gateway(handled: list[ActionRequest]) -> Iterator[Gateway]:
    def handler(request: ActionRequest, deadline: Any) -> dict[str, Any]:
        handled.append(request)
        return {"valid": True, "team_id": request.team.team_id}

    started = start_gateway({ACTION: handler})
    yield started
    started.client.close()
    started.server.shutdown()
