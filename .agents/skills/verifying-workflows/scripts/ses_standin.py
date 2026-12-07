#!/usr/bin/env python3
"""Local stand-in for the SES v2 `SendEmail` and `GetTenant` calls the PostHog test sender makes.

It relays each accepted message to maildev, or in `drop` mode accepts it and relays nothing,
and logs every acceptance to `<evidence-dir>/ses-standin.jsonl`. `control launch` starts it
with this run's token and SES key id; SKILL.md describes its checks and limits.
"""

import os
import re
import sys
import hmac
import json
import time
import uuid
import hashlib
import smtplib
import argparse
import threading
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from email.message import EmailMessage, Message
from email.utils import getaddresses
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote

SEND_EMAIL_PATH = "/v2/email/outbound-emails"
GET_TENANT_PATH = "/v2/email/tenants/get"
MODES = ("relay", "drop")
MAX_BODY_BYTES = 10 * 1024 * 1024
REQUEST_TIMEOUT_S = 30
MAX_CONNECTIONS = 16
MAX_ACCEPTED = 1000
MAILDEV_SMTP = ("127.0.0.1", 1025)
MAX_CLOCK_SKEW_S = 900
SIGV4 = re.compile(
    r"AWS4-HMAC-SHA256 Credential=([^/,\s]+)/(\d{8})/([^/,\s]+)/([^/,\s]+)/aws4_request, ?"
    r"SignedHeaders=([a-z0-9;-]+), ?Signature=([0-9a-f]{64})"
)


def signature_valid(method: str, target: str, headers: Message, body: bytes, key_id: str, secret: str) -> bool:
    match = SIGV4.fullmatch(headers.get("Authorization", ""))
    amz_date = headers.get("X-Amz-Date", "")
    try:
        signed_at = datetime.strptime(amz_date, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        return False
    if match is None or abs((datetime.now(UTC) - signed_at).total_seconds()) > MAX_CLOCK_SKEW_S:
        return False
    credential, day, region, service, signed_headers, signature = match.groups()
    names = signed_headers.split(";")
    if not hmac.compare_digest(credential, key_id) or day != amz_date[:8] or "host" not in names:
        return False
    path, _, query = target.partition("?")
    canonical_query = "&".join(
        sorted(f"{quote(name, safe='-_.~')}={quote(value, safe='-_.~')}" for name, value in parse_qsl(query, True))
    )
    canonical_headers = "".join(
        f"{name}:{','.join(' '.join(value.split()) for value in headers.get_all(name) or [])}\n" for name in names
    )
    canonical_request = "\n".join(
        (method, path, canonical_query, canonical_headers, signed_headers, hashlib.sha256(body).hexdigest())
    )
    scope = f"{day}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(
        ("AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical_request.encode()).hexdigest())
    )
    key = f"AWS4{secret}".encode()
    for part in (day, region, service, "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    return hmac.compare_digest(hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest(), signature)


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
    def __init__(self, evidence_dir: Path, tenant: str, token: str, key_id: str, secret: str) -> None:
        self.log_path = evidence_dir / "ses-standin.jsonl"
        self.mode = "relay"
        self.tenant = tenant
        self.token = token
        self.key_id = key_id
        self.secret = secret
        self.accepted = 0
        self.tenant_read_at: float | None = None
        self.lock = threading.Lock()
        evidence_dir.mkdir(parents=True, exist_ok=True)

    def reserve(self) -> bool:
        with self.lock:
            if self.accepted >= MAX_ACCEPTED:
                return False
            self.accepted += 1
            return True

    def release(self) -> None:
        with self.lock:
            self.accepted -= 1

    def send(self, request: dict[str, Any]) -> Accepted:
        simple = request["Content"]["Simple"]
        to = list(request.get("Destination", {}).get("ToAddresses", []))
        message_id = f"standin-{uuid.uuid4()}"
        received_at = datetime.now(UTC).isoformat()
        with self.lock:
            mode = self.mode
        if mode == "relay":
            self._relay(request["FromEmailAddress"], to, simple, message_id)
        record = Accepted(
            received_at=received_at,
            message_id=message_id,
            mode=mode,
            relayed=mode == "relay",
            from_address=request["FromEmailAddress"],
            to=to,
            subject=simple["Subject"]["Data"],
            tags={tag["Name"]: tag["Value"] for tag in request.get("EmailTags", [])},
        )
        with self.lock:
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
        with smtplib.SMTP(*MAILDEV_SMTP, timeout=10) as smtp:
            smtp.send_message(message, from_addr=getaddresses([from_address])[0][1], to_addrs=recipients)


class BoundedServer(ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler]) -> None:
        super().__init__(address, handler)
        self.connections = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self.connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.connections.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release()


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
            if self.path == "/_standin/mode":
                allowed = hmac.compare_digest(self.headers.get("X-Standin-Token", ""), standin.token)
            else:
                allowed = f"Credential={standin.key_id}/" in self.headers.get("Authorization", "")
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
            if self.path != "/_standin/mode" and not signature_valid(
                "POST", self.path, self.headers, body, standin.key_id, standin.secret
            ):
                self._reply(
                    403, {"message": "the request is not signed with this run's SES key"}, "AccessDeniedException"
                )
                return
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
            if not standin.reserve():
                self._reply(429, {"message": f"at most {MAX_ACCEPTED} sends per run"}, "LimitExceededException")
                return
            try:
                record = standin.send(json.loads(body))
            except (KeyError, TypeError, ValueError) as error:
                standin.release()
                self._reply(400, {"message": f"Malformed SendEmail request: {error}"}, "BadRequestException")
                return
            except OSError as error:
                standin.release()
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
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--tenant", required=True)
    args = parser.parse_args()
    token = os.environ.get("VERIFY_WORKFLOWS_STANDIN_TOKEN", "")
    key_id = os.environ.get("SES_ACCESS_KEY_ID", "")
    secret = os.environ.get("SES_SECRET_ACCESS_KEY", "")
    if not token or not secret or not key_id.startswith("VERIFYWORKFLOWS"):
        parser.error("start the stand-in through `control launch`, which sets its token and the run's SES key")
    standin = StandIn(args.evidence_dir, args.tenant, token, key_id, secret)
    server = BoundedServer(("127.0.0.1", args.port), make_handler(standin))
    sys.stderr.write(f"ses-standin listening on 127.0.0.1:{args.port}, mode relay\n")
    server.serve_forever()


if __name__ == "__main__":
    main()
