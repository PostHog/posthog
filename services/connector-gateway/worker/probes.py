"""The HTTP server for Kubernetes probes and Prometheus, on its own port so that probes never wait behind Flight calls."""

import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, CollectorRegistry, generate_latest

from .state import WorkerState

# Probes and scrapes need few connections. The cap and the read timeout keep idle or slow clients from holding
# threads and file descriptors that the Flight server needs.
DEFAULT_MAX_CONNECTIONS = 16
DEFAULT_REQUEST_TIMEOUT_SECONDS = 5.0


class _BoundedHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler], max_connections: int) -> None:
        super().__init__(address, handler)
        self._slots = threading.BoundedSemaphore(max_connections)

    def process_request(self, request: socket.socket | tuple[bytes, socket.socket], client_address: object) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: object
    ) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class ProbeServer:
    def __init__(
        self,
        host: str,
        port: int,
        state: WorkerState,
        registry: CollectorRegistry = REGISTRY,
        *,
        max_connections: int = DEFAULT_MAX_CONNECTIONS,
        request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        self._server = _BoundedHTTPServer(
            (host, port), _handler_class(state, registry, request_timeout_seconds), max_connections
        )
        self._thread = threading.Thread(target=self._server.serve_forever, name="probe-server", daemon=True)

    @property
    def port(self) -> int:
        return self._server.server_address[1]

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _handler_class(
    state: WorkerState, registry: CollectorRegistry, request_timeout_seconds: float
) -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        # `StreamRequestHandler` sets this as the socket timeout, so a client that sends no request is dropped.
        timeout = request_timeout_seconds

        def do_GET(self) -> None:
            if self.path == "/_liveness":
                self._send(200, b"ok", "text/plain")
            elif self.path == "/_readiness":
                if state.is_ready():
                    self._send(200, b"ready", "text/plain")
                else:
                    self._send(503, b"draining" if state.draining else b"starting", "text/plain")
            elif self.path == "/metrics":
                self._send(200, generate_latest(registry), CONTENT_TYPE_LATEST)
            else:
                self._send(404, b"not found", "text/plain")

        def log_message(self, format: str, *args: object) -> None:
            # Probes arrive every few seconds. A log line for each one is noise.
            return

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return _Handler
