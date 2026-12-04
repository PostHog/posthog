"""A local capture endpoint for the eval AI gateway's `$ai_generation` events.

Without a capture URL the gateway only logs a summary of each generation, which leaves out the
served service tier, cache and reasoning tokens, and per-part costs. Pointing it here keeps the
full property set for each eval run in one JSONL file. Prompt and completion bodies are dropped:
the agent log already holds the conversation.

The gateway sends through capture v1 (`rust/capture/src/v1/README.md`). This endpoint only records
what the gateway sent: it applies no capture limits, and nothing ingests the records, so `options`
are kept as sent and never applied to `properties`.
"""

from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

CAPTURE_AI_PATH = "/i/v1/ai/events"
LEGACY_CAPTURE_AI_PATH = "/i/v0/ai"

_DROPPED_PROPERTIES = frozenset({"$ai_input", "$ai_output", "$ai_output_choices", "$ai_tools"})

# The gateway sends each request in one write on localhost, so a read that waits this long is stalled.
REQUEST_TIMEOUT_SECONDS = 30.0


def parse_batch(body: bytes) -> list[dict[str, Any]] | None:
    """Read a capture v1 request body into one record per event, or None when it is not a valid batch."""
    try:
        payload = json.loads(body)
    except ValueError:
        return None
    batch = payload.get("batch") if isinstance(payload, dict) else None
    if not isinstance(batch, list) or not batch:
        return None
    records = []
    for event in batch:
        if (
            not isinstance(event, dict)
            or not isinstance(event.get("uuid"), str)
            or not isinstance(event.get("properties"), dict)
        ):
            return None
        properties = {key: value for key, value in event["properties"].items() if key not in _DROPPED_PROPERTIES}
        records.append({**event, "properties": properties})
    return records


def results_body(records: list[dict[str, Any]]) -> bytes:
    """Capture v1's 200 body: one result per event uuid. The gateway reads a missing or null `results` as a failed send."""
    return json.dumps({"results": {record["uuid"]: {"result": "ok"} for record in records}}).encode()


class _CaptureServer(ThreadingHTTPServer):
    # ThreadingHTTPServer runs handlers on daemon threads, which server_close() does not join.
    # Joining them makes the counts final when stop() returns. Python also joins them at exit
    # before atexit hooks run, so the handler's socket timeout bounds both waits.
    daemon_threads = False


class GenerationCapture:
    """Accepts capture v1 POSTs on localhost, appends each generation to `path`, and counts rejected requests."""

    def __init__(self, path: Path, *, request_timeout_seconds: float = REQUEST_TIMEOUT_SECONDS) -> None:
        self.path = path
        self.recorded = 0
        self.rejected = 0
        self._lock = threading.Lock()
        self._warned_paths: set[str] = set()
        capture = self

        class Handler(BaseHTTPRequestHandler):
            timeout = request_timeout_seconds

            def do_POST(self) -> None:
                path = self.path.split("?", 1)[0]
                try:
                    body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                except TimeoutError:
                    capture.reject(path)
                    self.close_connection = True
                    return
                records = parse_batch(body) if path == CAPTURE_AI_PATH else None
                if records is None:
                    capture.reject(path)
                    # Capture v1 clients treat a 400 as final, so the gateway does not retry it.
                    self.send_response(400)
                    self.end_headers()
                    return
                capture.append(records)
                response = results_body(records)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = _CaptureServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, name="ai-gateway-capture", daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host!s}:{port}"

    def append(self, records: list[dict[str, Any]]) -> None:
        lines = "".join(json.dumps(record, separators=(",", ":"), default=str) + "\n" for record in records)
        with self._lock, self.path.open("a", encoding="utf-8") as file:
            file.write(lines)
            self.recorded += len(records)

    def reject(self, path: str) -> None:
        with self._lock:
            self.rejected += 1
            first = path not in self._warned_paths
            self._warned_paths.add(path)
        if first and path == LEGACY_CAPTURE_AI_PATH:
            logger.warning(
                "The eval ai-gateway posted to %s, which this endpoint no longer serves. "
                "Its clone predates capture v1: pull the ai-gateway clone to record generations.",
                path,
            )
        elif first:
            logger.warning("Rejected a gateway capture request to %s that is not a capture v1 AI batch", path)

    def start(self) -> GenerationCapture:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch()
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
