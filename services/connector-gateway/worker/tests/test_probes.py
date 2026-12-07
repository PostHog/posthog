import socket
import urllib.error
import urllib.request
from collections.abc import Iterator

import pytest

from ..probes import ProbeServer
from ..state import WorkerState


@pytest.fixture
def probe() -> Iterator[tuple[ProbeServer, WorkerState]]:
    state = WorkerState(capacity=2)
    server = ProbeServer("127.0.0.1", 0, state)
    server.start()
    yield server, state
    server.stop()


def _get(server: ProbeServer, path: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{server.port}{path}", timeout=5) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


def test_readiness_follows_startup_and_drain(probe: tuple[ProbeServer, WorkerState]) -> None:
    server, state = probe

    starting = _get(server, "/_readiness")
    state.mark_ready()
    ready = _get(server, "/_readiness")
    state.begin_drain()
    draining = _get(server, "/_readiness")

    assert (starting, ready, draining) == ((503, "starting"), (200, "ready"), (503, "draining"))
    assert _get(server, "/_liveness") == (200, "ok")


def test_metrics_endpoint_serves_the_worker_metrics(probe: tuple[ProbeServer, WorkerState]) -> None:
    server, _ = probe

    status, body = _get(server, "/metrics")

    assert status == 200
    for name in (
        "connector_gateway_action_total",
        "connector_gateway_action_duration_seconds",
        "connector_gateway_in_flight",
        "connector_gateway_capacity",
        "connector_gateway_busy_total",
    ):
        assert f"# TYPE {name}" in body


def test_idle_and_excess_connections_do_not_block_probes() -> None:
    state = WorkerState(capacity=1)
    state.mark_ready()
    server = ProbeServer("127.0.0.1", 0, state, max_connections=1, request_timeout_seconds=0.2)
    server.start()
    idle = socket.create_connection(("127.0.0.1", server.port), timeout=10)
    try:
        # The idle connection holds the only slot, so the server closes the next one at once.
        with pytest.raises((urllib.error.URLError, ConnectionError)):
            _get(server, "/_readiness")
        # The server drops the idle connection after its read timeout and frees the slot.
        assert idle.recv(1) == b""
        assert _get(server, "/_readiness") == (200, "ready")
    finally:
        idle.close()
        server.stop()
