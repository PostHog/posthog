#!/usr/bin/env python3
"""Local stand-in for the two SES v2 calls the PostHog test sender needs.

The Node sandbox email worker sends through SES `SendEmail`, and dev points `SES_ENDPOINT`
at http://127.0.0.1:4566, where nothing listens. This server answers that call and relays
each message to maildev over SMTP, so a test-sender email lands in the local mail catcher.

The worker also refuses to send unless a Celery task has read the sender's SES tenant as
`ENABLED` in the last five minutes. That task calls `GetTenant`; with
`AWS_ENDPOINT_URL_SESV2` pointing here, this server answers it with an enabled tenant, and
counts only a read of the configured `--tenant` as the sync that launch and doctor wait for.

`POST /_standin/mode` switches between the modes, and only with this run's token in
`X-Standin-Token`, which `control launch` passes in `VERIFY_WORKFLOWS_STANDIN_TOKEN`.
The SES calls count only when signed with this run's access key id, which `control launch`
gives the stack in `SES_ACCESS_KEY_ID`, so another local process cannot add evidence.
`drop` mode accepts the call and returns a message id, as SES does, but relays nothing.
That is the failure a verification run must catch: the submission succeeds and the mail
never arrives.

Every accepted call is appended to `<evidence-dir>/ses-standin.jsonl`, up to `MAX_ACCEPTED`.
"""

from __future__ import annotations

import os
import sys
import hmac
import json
import time
import uuid
import smtplib
import argparse
import threading
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import getaddresses
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

SEND_EMAIL_PATH = "/v2/email/outbound-emails"
GET_TENANT_PATH = "/v2/email/tenants/get"
MODES = ("relay", "drop")
MAX_BODY_BYTES = 10 * 1024 * 1024
REQUEST_TIMEOUT_S = 30
MAX_CONCURRENT_REQUESTS = 16
MAX_ACCEPTED = 1000


@dataclass(frozen=True)
class Accepted:
    received_at: str
    message_id: str
    mode: str
    relayed: bool
    from_address: str
    to: list[str]
    subject: str
    tags: dict[str, str]


class StandIn:
    def __init__(
        self, smtp_host: str, smtp_port: int, evidence_dir: Path, mode: str, tenant: str, token: str, key_id: str
    ) -> None:
        self.smtp_host = smtp_host
        self.smtp_port = smtp_port
        self.log_path = evidence_dir / "ses-standin.jsonl"
        self.mode = mode
        self.tenant = tenant
        self.token = token
        self.key_id = key_id
        self.slots = threading.BoundedSemaphore(MAX_CONCURRENT_REQUESTS)
        self.accepted = 0
        self.tenant_read_at: float | None = None
        self.lock = threading.Lock()
        evidence_dir.mkdir(parents=True, exist_ok=True)

    def send(self, request: dict[str, Any]) -> Accepted:
        simple = request["Content"]["Simple"]
        to = list(request.get("Destination", {}).get("ToAddresses", []))
        message_id = f"standin-{uuid.uuid4()}"
        with self.lock:
            mode = self.mode
        if mode == "relay":
            self._relay(request["FromEmailAddress"], to, simple, message_id)
        record = Accepted(
            received_at=datetime.now(UTC).isoformat(),
            message_id=message_id,
            mode=mode,
            relayed=mode == "relay",
            from_address=request["FromEmailAddress"],
            to=to,
            subject=simple["Subject"]["Data"],
            tags={tag["Name"]: tag["Value"] for tag in request.get("EmailTags", [])},
        )
        with self.lock:
            self.accepted += 1
            with self.log_path.open("a") as log:
                log.write(json.dumps(asdict(record)) + "\n")
        return record

    def _relay(self, from_address: str, to: list[str], simple: dict[str, Any], message_id: str) -> None:
        message = EmailMessage()
        message["From"] = from_address
        message["To"] = ", ".join(to)
        message["Subject"] = simple["Subject"]["Data"]
        message["X-SES-Message-ID"] = message_id
        for header in simple.get("Headers", []):
            message[header["Name"]] = header["Value"]
        body = simple.get("Body", {})
        message.set_content(body.get("Text", {}).get("Data", ""))
        if "Html" in body:
            message.add_alternative(body["Html"]["Data"], subtype="html")
        recipients = [address for _, address in getaddresses(to)]
        with smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=10) as smtp:
            smtp.send_message(message, from_addr=getaddresses([from_address])[0][1], to_addrs=recipients)


def make_handler(standin: StandIn) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        timeout = REQUEST_TIMEOUT_S

        def do_GET(self) -> None:
            if self.path == "/_standin/health":
                read_at = standin.tenant_read_at
                age = None if read_at is None else round(time.monotonic() - read_at)
                self._reply(
                    200, {"ok": True, "mode": standin.mode, "accepted": standin.accepted, "tenant_read_age_s": age}
                )
                return
            self._reply(404, {"message": f"No such operation: GET {self.path}"}, "UnknownOperationException")

        def do_POST(self) -> None:
            if not standin.slots.acquire(blocking=False):
                self._reply(503, {"message": "too many concurrent requests"}, "TooManyRequestsException")
                return
            try:
                self._post()
            finally:
                standin.slots.release()

        def _signed_by_this_run(self) -> bool:
            authorization = self.headers.get("Authorization", "")
            return f"Credential={standin.key_id}/" in authorization

        def _post(self) -> None:
            if self.path == "/_standin/mode":
                allowed = hmac.compare_digest(self.headers.get("X-Standin-Token", ""), standin.token)
            else:
                allowed = self._signed_by_this_run()
            if not allowed:
                self._reply(403, {"message": "this stand-in serves only this run's stack"}, "AccessDeniedException")
                return
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                length = -1
            if not 0 <= length <= MAX_BODY_BYTES:
                self._reply(413, {"message": f"Content-Length must be 0 to {MAX_BODY_BYTES}"}, "BadRequestException")
                return
            body = self.rfile.read(length)
            if self.path == "/_standin/mode":
                mode = json.loads(body or b"{}").get("mode")
                if mode not in MODES:
                    self._reply(400, {"message": f"mode must be one of {', '.join(MODES)}"})
                    return
                with standin.lock:
                    standin.mode = mode
                self._reply(200, {"ok": True, "mode": mode})
                return
            if self.path == GET_TENANT_PATH:
                tenant_name = json.loads(body or b"{}").get("TenantName", "")
                if tenant_name == standin.tenant:
                    standin.tenant_read_at = time.monotonic()
                self._reply(200, {"Tenant": {"TenantName": tenant_name, "SendingStatus": "ENABLED"}})
                return
            if self.path != SEND_EMAIL_PATH:
                self._reply(404, {"message": f"No such operation: POST {self.path}"}, "UnknownOperationException")
                return
            if standin.accepted >= MAX_ACCEPTED:
                self._reply(
                    429, {"message": f"the stand-in keeps at most {MAX_ACCEPTED} sends"}, "LimitExceededException"
                )
                return
            try:
                record = standin.send(json.loads(body))
            except (KeyError, TypeError, ValueError) as error:
                self._reply(400, {"message": f"Malformed SendEmail request: {error}"}, "BadRequestException")
                return
            except OSError as error:
                self._reply(500, {"message": f"Relay to maildev failed: {error}"}, "InternalFailure")
                return
            self._reply(200, {"MessageId": record.message_id})

        def _reply(self, status: int, body: dict[str, Any], error_type: str | None = None) -> None:
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("x-amzn-RequestId", str(uuid.uuid4()))
            if error_type:
                self.send_header("x-amzn-ErrorType", error_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:
            sys.stderr.write(f"ses-standin: {format % args}\n")

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=4566)
    parser.add_argument("--smtp-host", default="127.0.0.1")
    parser.add_argument("--smtp-port", type=int, default=1025)
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--mode", choices=MODES, default="relay")
    parser.add_argument("--tenant", required=True)
    args = parser.parse_args()
    token = os.environ.get("VERIFY_WORKFLOWS_STANDIN_TOKEN", "")
    key_id = os.environ.get("SES_ACCESS_KEY_ID", "")
    if not token or not key_id.startswith("VERIFYWORKFLOWS"):
        parser.error("start the stand-in through `control launch`, which sets its token and the run's SES key id")
    standin = StandIn(args.smtp_host, args.smtp_port, args.evidence_dir, args.mode, args.tenant, token, key_id)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(standin))
    sys.stderr.write(f"ses-standin listening on 127.0.0.1:{args.port}, mode {args.mode}\n")
    server.serve_forever()


if __name__ == "__main__":
    main()
