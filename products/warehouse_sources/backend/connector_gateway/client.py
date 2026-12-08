"""The Arrow Flight client that sends a connector call to the connector gateway router.

Each call is one Flight DoAction: the type is the action, the body is the encoded `ActionRequest`, and the one
result is the encoded `ActionResponse`. A scoped service token signs each call, and it pins the hash of the body.
The client never retries: the router owns retries, because only the router knows if a worker started the work.
Django sends a call again only after a `TokenRefreshError`.

The router is an in-cluster service, reached over plaintext gRPC. The body and the result hold credentials and
customer data, so this module never logs them.
"""

import os
import time
import threading
from typing import Any, cast

from django.conf import settings

import pyarrow as pa
import structlog
from prometheus_client import Counter, Histogram
from pyarrow import flight

from products.warehouse_sources.backend.connector_gateway.contract import (
    ACTIONS,
    HEADER_AUTHORIZATION,
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    ActionRequest,
    ActionResponse,
    ContractError,
    decode_response,
    encode_request,
    routing_headers,
)
from products.warehouse_sources.backend.connector_gateway.minting import mint_request_token
from products.warehouse_sources.backend.facade.contracts import (
    CONNECTOR_GATEWAY_TIMEOUT_MESSAGE,
    CONNECTOR_GATEWAY_UNAVAILABLE_MESSAGE,
    ConnectorGatewayError,
    ConnectorGatewayUnavailableError,
)

logger = structlog.get_logger(__name__)

PLAINTEXT_SCHEME = "grpc://"
# Room for the Flight and gRPC framing around the body.
_FRAME_MARGIN_BYTES = 64 * 1024

CONNECTOR_GATEWAY_CLIENT_CALLS = Counter(
    "posthog_connector_gateway_client_calls_total",
    "Connector gateway calls from Django, by action and outcome",
    labelnames=["action", "outcome"],
)
CONNECTOR_GATEWAY_CLIENT_DURATION = Histogram(
    "posthog_connector_gateway_client_duration_seconds",
    "Time a Django caller spends on one connector gateway call, from encoding the request to a decoded response",
    labelnames=["action", "outcome"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 30.0, 60.0, 90.0, 110.0),
)


class ConnectorGatewayClient:
    """One Flight connection to the router. Use `get_client()`, which keeps one for each process."""

    def __init__(self, url: str) -> None:
        self.url = url
        self._client = flight.FlightClient(
            url,
            generic_options=[
                ("grpc.max_send_message_length", MAX_REQUEST_BYTES + _FRAME_MARGIN_BYTES),
                ("grpc.max_receive_message_length", MAX_RESPONSE_BYTES + _FRAME_MARGIN_BYTES),
                # The web pods set HTTP(S)_PROXY to the egress proxy, and gRPC honours it by default, but the
                # router is an in-cluster service that the call must reach directly.
                ("grpc.enable_http_proxy", 0),
            ],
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
            outcome = "ok" if response.error is None else _error_label(response)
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
        headers = {**routing_headers(request), HEADER_AUTHORIZATION: f"Bearer {mint_request_token(request, body)}"}
        # The deadline header is the budget of this call. The gRPC deadline is the action's hard cap, so the
        # router answers a call that runs out of budget before the channel gives up on it.
        options = flight.FlightCallOptions(
            timeout=ACTIONS[request.action].max_timeout_seconds,
            # pyarrow reads header names and values as bytes, though its type stubs say str.
            headers=cast(Any, [(name.encode(), value.encode()) for name, value in headers.items()]),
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
            response = decode_response(results[0].body.to_pybytes())
        except ContractError as error:
            raise ConnectorGatewayError(
                f"The connector gateway sent a malformed response: {error}", request_id=request.request_id
            ) from error
        if response.request_id != request.request_id or response.action != request.action.value:
            raise ConnectorGatewayError("The connector gateway answered another request", request_id=request.request_id)
        return response

    def _log_transport_failure(self, request: ActionRequest, error: Exception) -> None:
        # The Flight error text holds the router's status detail, never the request body.
        logger.warning(
            "connector_gateway_client_transport_failed",
            action=str(request.action),
            request_id=request.request_id,
            error_type=type(error).__name__,
            error=str(error)[:500],
        )


def _error_label(response: ActionResponse) -> str:
    error = response.error
    if error is None:
        return "ok"
    return f"{error.category}:{getattr(error, 'kind', None) or getattr(error, 'code', None) or 'refresh'}"


_lock = threading.Lock()
_client: ConnectorGatewayClient | None = None
_client_pid: int | None = None


def get_client() -> ConnectorGatewayClient:
    """The client of this process, made on first use.

    Granian loads the app before it forks the workers, and a gRPC channel does not survive a fork. So the cache is
    keyed by the process id, and a forked worker makes its own client.
    """
    global _client, _client_pid
    url = settings.CONNECTOR_GATEWAY_URL
    pid = os.getpid()
    with _lock:
        if _client is None or _client_pid != pid or _client.url != url:
            replacement = ConnectorGatewayClient(url)
            # The parent's channel belongs to the parent, so a forked child drops it without a close.
            if _client is not None and _client_pid == pid:
                _client.close()
            _client, _client_pid = replacement, pid
            logger.info("connector_gateway_client_created", plaintext=True)
        return _client
