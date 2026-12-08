import time
import datetime
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest

import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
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
from ..server import ConnectorGatewayServer, TlsMaterial, flight_location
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
        # pyarrow-stubs types headers as str pairs, but pyarrow requires bytes.
        encoded = [(name.encode(), value.encode()) for name, value in headers.items()]
        options = flight.FlightCallOptions(headers=encoded)  # type: ignore[arg-type]
        results = list(self.client.do_action(flight.Action(action_type, body), options=options))
        assert len(results) == 1
        return decode_response(results[0].body.to_pybytes())

    def call_request(self, request: ActionRequest, **header_overrides: str) -> ActionResponse:
        body = encode_request(request)
        return self.call(str(request.action), body, {**call_headers(request, body), **header_overrides})


def start_gateway(
    handlers: dict[ConnectorAction, Handler],
    *,
    capacity: int = 4,
    tls: TlsMaterial | None = None,
    client_cert_pem: str | None = None,
    client_key_pem: str | None = None,
) -> Gateway:
    registry = ActionRegistry(handlers.items())
    state = WorkerState(capacity)
    server = ConnectorGatewayServer(
        flight_location("localhost", 0, tls=tls is not None),
        dispatcher=InlineDispatcher(registry),
        state=state,
        jwt_keys=["older-key", JWT_KEY],
        tls=tls,
    )
    state.mark_ready()
    client = flight.FlightClient(
        flight_location("localhost", server.port, tls=tls is not None),
        tls_root_certs=tls.cert_pem if tls else None,
        cert_chain=client_cert_pem,
        private_key=client_key_pem,
    )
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


@dataclass(frozen=True, kw_only=True, slots=True)
class Certificates:
    server: TlsMaterial
    client_cert_pem: str
    client_key_pem: str = field(repr=False)


def make_certificates(*, require_client_cert: bool) -> Certificates:
    ca_key, ca_cert = _certificate("test-ca", issuer=None, is_ca=True)
    server_key, server_cert = _certificate("localhost", issuer=(ca_key, ca_cert), is_ca=False)
    client_key, client_cert = _certificate("router", issuer=(ca_key, ca_cert), is_ca=False)
    ca_pem = _cert_pem(ca_cert)
    return Certificates(
        # The chain lets a client that trusts only the CA verify the server.
        server=TlsMaterial(
            cert_pem=_cert_pem(server_cert) + ca_pem,
            key_pem=_key_pem(server_key),
            client_ca_pem=ca_pem if require_client_cert else None,
        ),
        client_cert_pem=_cert_pem(client_cert),
        client_key_pem=_key_pem(client_key),
    )


def _certificate(
    name: str, *, issuer: tuple[ec.EllipticCurvePrivateKey, x509.Certificate] | None, is_ca: bool
) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    signing_key, issuer_name = (key, subject) if issuer is None else (issuer[0], issuer[1].subject)
    now = datetime.datetime.now(datetime.UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=is_ca, path_length=None), critical=True)
    )
    if not is_ca:
        builder = builder.add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
    return key, builder.sign(signing_key, hashes.SHA256())


def _cert_pem(cert: x509.Certificate) -> str:
    return cert.public_bytes(serialization.Encoding.PEM).decode()


def _key_pem(key: ec.EllipticCurvePrivateKey) -> str:
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
