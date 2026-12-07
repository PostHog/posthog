"""The HTTP server for Kubernetes probes and Prometheus, on its own port so that probes never wait behind Flight calls."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, CollectorRegistry, generate_latest

from .state import WorkerState


class ProbeServer:
    def __init__(self, host: str, port: int, state: WorkerState, registry: CollectorRegistry = REGISTRY) -> None:
        self._server = ThreadingHTTPServer((host, port), _handler_class(state, registry))
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, name="probe-server", daemon=True)

    @property
    def port(self) -> int:
        return self._server.server_address[1]

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _handler_class(state: WorkerState, registry: CollectorRegistry) -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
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
