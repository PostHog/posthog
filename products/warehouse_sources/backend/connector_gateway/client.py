"""The Arrow Flight client that sends a connector call to the connector gateway router.

Each call is one Flight DoAction: the type is the action, the body is the encoded `ActionRequest`, and
the one result is the encoded `ActionResponse`. A scoped service token signs each call, and it pins the
hash of the body. The client never retries: the router owns retries, because only the router knows if
a worker started the work. Django sends a call again only after a `token_refresh_required` answer.

The body and the result hold credentials and customer data, so this module never logs them.
"""

import os
import time
import threading
from typing import Any

from django.conf import settings

import pyarrow as pa
import structlog
from prometheus_client import Counter, Gauge, Histogram
from pyarrow import flight

from products.warehouse_sources.backend.connector_gateway.contract import (
    ACTIONS,
    HEADER_ACTION,
    HEADER_AUTHORIZATION,
    HEADER_DEADLINE_MS,
    HEADER_IDEMPOTENT,
    HEADER_REQUEST_ID,
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    ActionRequest,
    ActionResponse,
    ContractError,
    decode_response,
    encode_request,
)
from products.warehouse_sources.backend.connector_gateway.minting import mint_request_token
from products.warehouse_sources.backend.facade.contracts import (
    CONNECTOR_GATEWAY_TIMEOUT_MESSAGE,
    CONNECTOR_GATEWAY_UNAVAILABLE_MESSAGE,
    ConnectorGatewayError,
    ConnectorGatewayUnavailableError,
)

logger = structlog.get_logger(__name__)

# Time for the call to reach the router and for the answer to come back, after the action's own timeout.
TRANSPORT_MARGIN_SECONDS = 5
TLS_SCHEME = "grpc+tls://"
# Room for the Flight and gRPC framing around the body.
_FRAME_MARGIN_BYTES = 64 * 1024

CONNECTOR_GATEWAY_CLIENT_CALLS = Counter(
    "posthog_connector_gateway_client_calls_total",
    "Connector gateway calls from Django, by action and outcome",
    labelnames=["action", "outcome"],
)
CONNECTOR_GATEWAY_CLIENT_TLS = Gauge(
    "posthog_connector_gateway_client_tls",
    "1 when this process reaches the connector gateway router over TLS, 0 for plaintext gRPC",
)
CONNECTOR_GATEWAY_CLIENT_DURATION = Histogram(
    "posthog_connector_gateway_client_duration_seconds",
    "Time a Django caller spends on one connector gateway call, from encoding the request to a decoded response",
    labelnames=["action", "outcome"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 30.0, 60.0, 90.0),
)


class ConnectorGatewayClient:
    """One Flight connection to the router. Use `get_client()`, which keeps one for each process."""

    def __init__(self, url: str, *, tls_ca_file: str = "") -> None:
        # The URL scheme picks the channel: `grpc://` is plaintext, the default inside the cluster, and `grpc+tls://`
        # verifies the router's certificate against the CA in `tls_ca_file`, or the system roots when it is empty.
        # There is no certificate pinning and no option to skip the check.
        # The web pods set HTTP(S)_PROXY to the egress proxy, and gRPC honours it by default, but the router is an
        # in-cluster service that the call must reach directly.
        self.url = url
        self.tls_ca_file = tls_ca_file
        self.tls = url.startswith(TLS_SCHEME)
        options: dict[str, Any] = {}
        if tls_ca_file and self.tls:
            options["tls_root_certs"] = _read_ca(tls_ca_file)
        self._client = flight.FlightClient(
            url,
            generic_options=[
                ("grpc.max_send_message_length", MAX_REQUEST_BYTES + _FRAME_MARGIN_BYTES),
                ("grpc.max_receive_message_length", MAX_RESPONSE_BYTES + _FRAME_MARGIN_BYTES),
                ("grpc.enable_http_proxy", 0),
            ],
            **options,
        )

    def call(self, request: ActionRequest) -> ActionResponse:
        """Send one request. A transport failure raises `ConnectorGatewayUnavailableError`.

        A response with an error comes back as a response, so the caller decides what it means.
        """
        action = str(request.action)
        started = time.monotonic()
        outcome = "client_error"
        try:
            response = self._call(request)
            outcome = "ok" if response.error is None else str(response.error.kind)
            return response
        except ConnectorGatewayUnavailableError as error:
            outcome = "transport_timeout" if isinstance(error.__cause__, flight.FlightTimedOutError) else "unavailable"
            raise
        except ConnectorGatewayError:
            outcome = "malformed"
            raise
        finally:
            duration = time.monotonic() - started
            CONNECTOR_GATEWAY_CLIENT_CALLS.labels(action=action, outcome=outcome).inc()
            CONNECTOR_GATEWAY_CLIENT_DURATION.labels(action=action, outcome=outcome).observe(duration)
            logger.info(
                "connector_gateway_client_call",
                action=action,
                source_type=request.config.source_type,
                team_id=request.team.team_id,
                request_id=request.request_id,
                outcome=outcome,
                duration_ms=int(duration * 1000),
            )

    def close(self) -> None:
        self._client.close()

    def _call(self, request: ActionRequest) -> ActionResponse:
        try:
            body = encode_request(request)
        except ContractError as error:
            raise ConnectorGatewayError(
                f"The request could not be encoded: {error}", request_id=request.request_id
            ) from error
        spec = ACTIONS[request.action]
        headers = {
            HEADER_AUTHORIZATION: f"Bearer {mint_request_token(request, body)}",
            HEADER_ACTION: str(request.action),
            HEADER_IDEMPOTENT: "true" if spec.idempotent else "false",
            HEADER_REQUEST_ID: request.request_id,
            HEADER_DEADLINE_MS: str(int(request.deadline_seconds * 1000)),
        }
        options = flight.FlightCallOptions(
            timeout=spec.timeout_seconds + TRANSPORT_MARGIN_SECONDS,
            headers=[(name.encode(), value.encode()) for name, value in headers.items()],
        )
        try:
            results = list(self._client.do_action(flight.Action(str(request.action), body), options=options))
        except flight.FlightTimedOutError as error:
            self._log_transport_failure(request, error)
            raise ConnectorGatewayUnavailableError(
                CONNECTOR_GATEWAY_TIMEOUT_MESSAGE, request_id=request.request_id
            ) from error
        except (pa.ArrowException, OSError) as error:
            self._log_transport_failure(request, error)
            raise ConnectorGatewayUnavailableError(
                CONNECTOR_GATEWAY_UNAVAILABLE_MESSAGE, request_id=request.request_id
            ) from error

        if len(results) != 1:
            raise ConnectorGatewayError(
                f"The connector gateway sent {len(results)} results instead of one", request_id=request.request_id
            )
        try:
            return decode_response(results[0].body.to_pybytes())
        except ContractError as error:
            raise ConnectorGatewayError(
                f"The connector gateway sent a malformed response: {error}", request_id=request.request_id
            ) from error

    def _log_transport_failure(self, request: ActionRequest, error: Exception) -> None:
        # The Flight error text holds the router's status detail, never the request body.
        logger.warning(
            "connector_gateway_client_transport_failed",
            action=str(request.action),
            request_id=request.request_id,
            error_type=type(error).__name__,
            error=str(error)[:500],
        )


def _read_ca(path: str) -> bytes:
    try:
        with open(path, "rb") as ca_file:
            return ca_file.read()
    except OSError as error:
        # Trusting the system roots instead would hide a broken mount until the router's certificate changes.
        logger.exception("connector_gateway_client_ca_unreadable", path=path)
        raise ConnectorGatewayUnavailableError(CONNECTOR_GATEWAY_UNAVAILABLE_MESSAGE) from error


_lock = threading.Lock()
_client: ConnectorGatewayClient | None = None
_client_pid: int | None = None


def get_client() -> ConnectorGatewayClient:
    """The client of this process, made on first use.

    Granian loads the app before it forks the workers, and a gRPC channel does not survive a fork. So the
    cache is keyed by the process id, and a forked worker makes its own client.
    """
    global _client, _client_pid
    url = settings.CONNECTOR_GATEWAY_URL
    tls_ca_file = settings.CONNECTOR_GATEWAY_TLS_CA_FILE
    pid = os.getpid()
    with _lock:
        if _client is None or _client_pid != pid or _client.url != url or _client.tls_ca_file != tls_ca_file:
            replacement = ConnectorGatewayClient(url, tls_ca_file=tls_ca_file)
            # The parent's channel belongs to the parent, so a forked child drops it without a close.
            if _client is not None and _client_pid == pid:
                _client.close()
            _client, _client_pid = replacement, pid
            CONNECTOR_GATEWAY_CLIENT_TLS.set(1 if replacement.tls else 0)
            logger.info(
                "connector_gateway_client_created", tls=replacement.tls, custom_ca=bool(replacement.tls_ca_file)
            )
        return _client
