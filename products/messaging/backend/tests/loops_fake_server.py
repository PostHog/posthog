"""A local HTTP server that answers the way the Loops API reference describes, from invented data.

Written from https://loops.so/docs/api-reference and its pages for the API key test, mailing lists, transactional
emails, campaigns and email messages. Nothing here has been compared with a real account.

Tests start it in a thread. To drive the import by hand, run it on its own and patch `_API_URL` in `posthog/egress/loops/transport.py` to point at it:

    python products/messaging/backend/tests/loops_fake_server.py --port 18960 --transactional 120

`POST /__control/fail` queues failures, `GET /__control/requests` lists what arrived, and `POST /__control/reset` clears
both. They exist only here.
"""

import re
import copy
import json
import time
import argparse
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

FIXTURE = Path(__file__).parent / "fixtures" / "loops_account.json"
MIN_PER_PAGE = 10
MAX_PER_PAGE = 50


class FakeLoops:
    def __init__(self, data: dict[str, Any] | None = None) -> None:
        self.data = data if data is not None else json.loads(FIXTURE.read_text())
        self.requests: list[dict[str, Any]] = []
        self.failures: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def fail(
        self, path_pattern: str, status: int, times: int = 1, body: Any = None, headers: dict[str, str] | None = None
    ) -> None:
        with self._lock:
            self.failures.append(
                {
                    "pattern": path_pattern,
                    "status": status,
                    "times": times,
                    "body": body if body is not None else {"success": False, "message": f"Invented failure {status}"},
                    "headers": headers or {},
                }
            )

    def reset(self) -> None:
        with self._lock:
            self.failures = []
            self.requests = []

    def _take_failure(self, path: str) -> dict[str, Any] | None:
        with self._lock:
            for failure in self.failures:
                if failure["times"] > 0 and re.fullmatch(failure["pattern"], path):
                    failure["times"] -= 1
                    return failure
        return None

    def answer(self, method: str, target: str, headers: Any) -> tuple[int, Any, dict[str, str]]:
        parsed = urlparse(target)
        path = parsed.path.removeprefix("/api")
        query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
        with self._lock:
            self.requests.append(
                {
                    "at": time.monotonic(),
                    "method": method,
                    "path": path,
                    "query": query,
                    "authorization": headers.get("Authorization"),
                }
            )
        if method != "GET":
            return 405, {"success": False, "message": "The import must only read."}, {}
        if headers.get("Authorization") != f"Bearer {self.data['api_key']}":
            return 401, {"success": False, "message": "Invalid API key", "error": "Invalid API key"}, {}
        if failure := self._take_failure(path):
            return failure["status"], failure["body"], failure["headers"]
        limit = {"x-ratelimit-limit": "10", "x-ratelimit-remaining": "9"}
        if path == "/v1/api-key":
            return 200, {"success": True, "teamName": self.data["team_name"]}, limit
        if path == "/v1/lists":
            return 200, self.data["lists"], limit
        if path == "/v1/transactional-emails":
            rows = [_with_url(row, "transactional") for row in self.data["transactional_emails"]]
            return _paged(rows, query, limit)
        if path == "/v1/campaigns":
            return _paged([_with_url(row, "campaigns") for row in self.data["campaigns"]], query, limit)
        if match := re.fullmatch(r"/v1/email-messages/([^/]+)", path):
            message_id = match.group(1)
            if message_id in self.data["mjml_messages"]:
                return 409, {"message": "Email message uses MJML format or content cannot be parsed."}, limit
            message = self.data["email_messages"].get(message_id)
            if message is None:
                return 404, {"message": "Email message not found."}, limit
            return 200, _full_message(message_id, message), limit
        return 404, {"message": "Not found."}, limit


def _with_url(row: dict[str, Any], kind: str) -> dict[str, Any]:
    return {**row, "url": f"https://app.loops.so/{kind}/{row['id']}"}


def _full_message(message_id: str, message: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": message_id,
        "contentRevisionId": f"rev{message_id}",
        "updatedAt": "2026-03-02T10:00:00.000Z",
        "footerId": None,
        **message,
    }


def _paged(rows: list[dict[str, Any]], query: dict[str, str], headers: dict[str, str]) -> tuple[int, Any, dict]:
    try:
        per_page = int(query.get("perPage", "20"))
    except ValueError:
        return 400, {"message": "perPage must be a number."}, headers
    if not MIN_PER_PAGE <= per_page <= MAX_PER_PAGE:
        return 400, {"message": f"perPage must be between {MIN_PER_PAGE} and {MAX_PER_PAGE}."}, headers
    # The cursor is opaque to callers. Here it is the id of the first row of the page.
    start = 0
    if cursor := query.get("cursor"):
        start = next((index for index, row in enumerate(rows) if row["id"] == cursor), -1)
        if start < 0:
            return 400, {"message": "Invalid cursor."}, headers
    page = rows[start : start + per_page]
    following = rows[start + per_page : start + per_page + 1]
    total_pages = max(1, -(-len(rows) // per_page))
    return (
        200,
        {
            "pagination": {
                "totalResults": len(rows),
                "returnedResults": len(page),
                "perPage": per_page,
                "totalPages": total_pages,
                "nextCursor": following[0]["id"] if following else None,
                "nextPage": None,
            },
            "data": page,
        },
        headers,
    )


def with_scale(data: dict[str, Any], transactional: int) -> dict[str, Any]:
    scaled = copy.deepcopy(data)
    for index in range(transactional):
        message_id = f"msgbulk{index:018d}"
        scaled["transactional_emails"].append(
            {
                "id": f"txnbulk{index:018d}",
                "name": f"Bulk email {index}",
                "draftEmailMessageId": None,
                "publishedEmailMessageId": message_id,
                "transactionalGroupId": None,
                "createdAt": "2026-03-01T10:00:00.000Z",
                "updatedAt": "2026-03-01T10:00:00.000Z",
                "dataVariables": ["name"],
            }
        )
        scaled["email_messages"][message_id] = {
            "subject": f"Bulk {index} for {{data.name}}",
            "previewText": "",
            "fromName": "Bulk",
            "fromEmail": "hello",
            "replyToEmail": "",
            "emailFormat": "styled",
            "lmx": "<Paragraph>Hello {data.name}</Paragraph>",
        }
    return scaled


def start_server(fake: FakeLoops, port: int = 0) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: Any, headers: dict[str, str] | None = None) -> None:
            encoded = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(encoded)

        def _control(self) -> bool:
            path = urlparse(self.path).path
            if not path.startswith("/__control/"):
                return False
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length)) if length else {}
            if path == "/__control/fail":
                fake.fail(**payload)
            elif path == "/__control/reset":
                fake.reset()
            elif path == "/__control/data":
                fake.data = payload
            self._send(200, fake.requests if path == "/__control/requests" else {"ok": True})
            return True

        def _handle(self, method: str) -> None:
            if not self._control():
                self._send(*fake.answer(method, self.path, self.headers))

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

        def do_PUT(self) -> None:
            self._handle("PUT")

        def do_DELETE(self) -> None:
            self._handle("DELETE")

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=18960)
    parser.add_argument("--transactional", type=int, default=0)
    args = parser.parse_args()
    start_server(FakeLoops(with_scale(json.loads(FIXTURE.read_text()), args.transactional)), args.port)
    threading.Event().wait()
