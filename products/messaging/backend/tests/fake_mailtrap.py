"""A real HTTP server that answers the way Mailtrap's account API docs describe, from invented data.

Tests start it on a local port and patch `_API_URL` in `posthog/egress/mailtrap/transport.py` to its URL. To drive
the whole product by hand, run it from a shell and patch `_API_URL` the same way in the running processes:

    python products/messaging/backend/tests/fake_mailtrap.py --port 8793

`POST /__control` sets failures, replaces parts of the account, or grows a list, and `GET /__requests` returns what it
received. Shapes follow https://docs.mailtrap.io/api-docs: bare arrays for accounts, templates, lists and suppressions,
`{"data": [...]}` for domains, and `{"data", "pagination": {"next_token"}}` for contacts.
"""

import json
import argparse
import threading
from collections import defaultdict
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

FULL_TOKEN = "0123456789abcdef0123456789abcdef"
# Reads domains and templates, but has no access to contacts or suppressions.
DOMAIN_ONLY_TOKEN = "fedcba9876543210fedcba9876543210"
EMPTY_TOKEN = "00000000000000000000000000000000"
CONTACT_PAGE_LIMIT = 50
SUPPRESSION_PAGE_LIMIT = 1000


def suppression(n: int, kind: str, email: str, stream: str = "any") -> dict[str, Any]:
    return {
        "id": f"00000000-0000-4000-8000-{n:012d}",
        "type": kind,
        "created_at": f"2026-10-{1 + n % 28:02d}T12:00:00.000Z",
        "email": email,
        "sending_stream": stream,
        "domain_name": "mail.example.com",
        "message_bounce_category": "Bad mailbox" if kind == "hard bounce" else None,
        "message_category": None,
        "message_client_ip": None,
        "message_created_at": None,
        "message_esp_response": "550 5.1.1 user unknown" if kind == "hard bounce" else None,
        "message_esp_server_type": None,
        "message_outgoing_ip": None,
        "message_recipient_mx_name": None,
        "message_sender_email": None,
        "message_subject": None,
    }


def _contact(n: int, email: str, status: str, list_ids: list[int], **fields: Any) -> dict[str, Any]:
    return {
        "id": f"0a1b2c3d-0000-4000-8000-{n:012d}",
        "email": email,
        "fields": fields,
        "list_ids": list_ids,
        "status": status,
        "created_at": 1767225600000 + n,
        "updated_at": 1767225600000 + n,
    }


ACCOUNT: dict[str, Any] = {
    "accounts": [{"id": 3814, "name": "Example Co", "access_levels": [1000]}],
    "domains": [
        {
            "id": 101,
            "domain_name": "mail.example.com",
            "demo": False,
            "compliance_status": "compliant",
            "dns_verified": True,
            "dns_verified_at": "2026-11-02T10:15:00.000Z",
            "dns_records": [
                {
                    "key": "verification",
                    "domain": "mail.example.com",
                    "name": "mt-verify",
                    "status": "pass",
                    "type": "CNAME",
                    "value": "smtp.mailtrap.live",
                },
                {
                    "key": "spf",
                    "domain": "mail.example.com",
                    "name": "mail.example.com",
                    "status": "pass",
                    "type": "TXT",
                    "value": "v=spf1 include:_spf.smtp.mailtrap.live ~all",
                },
                {
                    "key": "dkim1",
                    "domain": "mail.example.com",
                    "name": "rwmt1._domainkey",
                    "status": "pass",
                    "type": "CNAME",
                    "value": "rwmt1.dkim.smtp.mailtrap.live",
                },
                {
                    "key": "return_path",
                    "domain": "mail.example.com",
                    "name": "feedback.mail.example.com",
                    "status": "pass",
                    "type": "MX",
                    "value": "10 feedback-smtp.mailtrap.live",
                },
            ],
            "open_tracking_enabled": True,
            "click_tracking_enabled": True,
            "tracking_opt_out_enabled": False,
            "auto_unsubscribe_link_enabled": True,
            "custom_domain_tracking_enabled": False,
            "health_alerts_enabled": True,
            "critical_alerts_enabled": True,
            "alert_recipient_email": None,
            "inbound_enabled": False,
            "inbound_verified": False,
            "permissions": {"can_read": True, "can_update": True, "can_destroy": True},
        },
        {
            "id": 102,
            "domain_name": "news.example.org",
            "demo": False,
            "compliance_status": "unverified_dns",
            "dns_verified": False,
            "dns_verified_at": None,
            "dns_records": [],
            "auto_unsubscribe_link_enabled": False,
            "permissions": {"can_read": True, "can_update": True, "can_destroy": True},
        },
        {
            "id": 103,
            "domain_name": "demomailtrap.co",
            "demo": True,
            "compliance_status": "demo",
            "dns_verified": True,
            "dns_records": [],
            "permissions": {"can_read": True, "can_update": False, "can_destroy": False},
        },
    ],
    "templates": [
        {
            "id": 77,
            "uuid": "2f45b0aa-bbed-432f-95e4-e145e1965ba2",
            "name": "Welcome 👋",
            "category": "Onboarding",
            "subject": "Welcome, {{user_name}}!",
            "body_html": (
                "<p>Hi {{user_name}},</p>{{#if trial_days}}<p>Your trial lasts {{trial_days}} days.</p>{{/if}}"
                "<ul>{{#each tips}}<li>{{this}}</li>{{/each}}</ul>"
            ),
            "body_text": "Hi {{user_name}}",
            "created_at": "2026-05-01T09:00:00.000Z",
            "updated_at": "2026-05-02T09:00:00.000Z",
        },
        {
            "id": 78,
            "uuid": "9b0e7c1d-3a4f-4e5d-8c6b-7a8f9e0d1c2b",
            "name": "Receipt",
            "category": "Billing",
            "subject": "Receipt {{order.id}}",
            "body_html": "<p>Total: {{formatCurrency order.total}}</p>",
            "body_text": "",
            "created_at": "2026-05-01T09:00:00.000Z",
            "updated_at": "2026-05-02T09:00:00.000Z",
        },
        {
            "id": 79,
            "uuid": "c0ffee00-0000-4000-8000-000000000079",
            "name": "Blank draft",
            "category": "",
            "subject": "",
            "body_html": "",
            "body_text": "",
            "created_at": "2026-05-01T09:00:00.000Z",
            "updated_at": "2026-05-02T09:00:00.000Z",
        },
    ],
    "lists": [{"id": 1, "name": "Newsletter"}, {"id": 2, "name": "Beta testers ✨"}, {"id": 3, "name": "Empty list"}],
    "contacts": [
        _contact(1, "ana@example.com", "subscribed", [1, 2], first_name="Ana", company="Acme", plan="pro"),
        _contact(2, "Bo@Example.com", "subscribed", [1], first_name="Bo", signed_up_on="2026-01-15"),
        _contact(3, "chloé.unsub@example.com", "unsubscribed", [1], first_name="Chloé"),
        _contact(4, "dan@example.com", "unsubscribed", [2], first_name="Dan"),
        _contact(5, "not-an-email", "subscribed", [1]),
        _contact(6, "emile@example.com", "subscribed", [2], first_name="Émile", vip=True, score=4.5),
    ],
    "suppressions": [
        suppression(1, "hard bounce", "bounced@example.com", "transactional"),
        suppression(2, "spam complaint", "complainer@example.com", "bulk"),
        suppression(3, "unsubscription", "leaver@example.com", "bulk"),
        suppression(4, "manual import", "manual@example.com"),
        # The same address bounced and then complained: the bounce still wins.
        suppression(5, "hard bounce", "Both@Example.com", "transactional"),
        suppression(6, "spam complaint", "both@example.com", "bulk"),
        suppression(7, "hard bounce", "", "transactional"),
        suppression(8, "greylisted", "unknown-kind@example.com"),
        # Mailtrap marks a contact unsubscribed when its address is anywhere in the suppression list.
        suppression(10, "unsubscription", "chloé.unsub@example.com", "bulk"),
        suppression(11, "unsubscription", "dan@example.com", "bulk"),
    ],
}


class FakeMailtrapState:
    def __init__(self) -> None:
        self.account: dict[str, Any] = deepcopy(ACCOUNT)
        self.requests: list[dict[str, Any]] = []
        # Path -> statuses to answer with before answering normally.
        self.failures: dict[str, list[int]] = defaultdict(list)
        # Answers every page with the same cursor, as a broken one would: the same next_token for contacts, and the
        # first page of suppressions whatever last_id asks for.
        self.stuck_cursor = False
        # Answers contacts pages with two cursors in turn, so no cursor repeats the one before it.
        self.alternating_cursor = False
        self.lock = threading.Lock()

    def grow(self, kind: str, count: int) -> None:
        if kind == "suppressions":
            start = len(self.account["suppressions"]) + 100
            self.account["suppressions"].extend(
                suppression(start + i, "hard bounce", f"bulk-bounce-{i}@example.com") for i in range(count)
            )
        elif kind == "contacts":
            start = len(self.account["contacts"]) + 100
            self.account["contacts"].extend(
                _contact(start + i, f"grown-{i}@example.com", "subscribed", [1], first_name=f"Grown {i}")
                for i in range(count)
            )


class _Handler(BaseHTTPRequestHandler):
    server: "FakeMailtrapServer"

    def log_message(self, *args: Any) -> None:
        pass

    def do_POST(self) -> None:
        if self.path != "/__control":
            return self._send(404, {"error": "Not found"})
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        state = self.server.state
        with state.lock:
            if body.get("clear"):
                state.failures.clear()
                state.requests.clear()
                state.account = deepcopy(ACCOUNT)
            state.stuck_cursor = bool(body.get("stuck_cursor", state.stuck_cursor))
            for path, statuses in body.get("failures", {}).items():
                state.failures[path] = list(statuses)
            state.account.update(body.get("account", {}))
            for kind, count in body.get("grow", {}).items():
                state.grow(kind, int(count))
        self._send(200, {"ok": True})

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = {key: values[-1] for key, values in parse_qs(parsed.query).items()}
        state = self.server.state
        if path == "/__requests":
            with state.lock:
                return self._send(200, list(state.requests))
        token = self.headers.get("Api-Token", "")
        with state.lock:
            # The token is a secret in real life, so the log keeps only whether one came.
            state.requests.append({"path": path, "query": query, "has_token": bool(token)})
            failures = state.failures.get(path)
            if failures:
                status = failures.pop(0)
                return self._send(status, {"errors": f"Forced {status}"})
            account = state.account if token != EMPTY_TOKEN else _empty()
            if token not in (FULL_TOKEN, DOMAIN_ONLY_TOKEN, EMPTY_TOKEN):
                return self._send(401, {"error": "Incorrect API token"})
            if token == DOMAIN_ONLY_TOKEN and path.startswith(("/api/contacts", "/api/suppressions")):
                return self._send(403, {"errors": "Access forbidden"})
            status, body = _route(
                account, path, query, self.server.state.stuck_cursor, self.server.state.alternating_cursor
            )
        self._send(status, body)

    def _send(self, status: int, body: Any) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _empty() -> dict[str, Any]:
    return {
        "accounts": ACCOUNT["accounts"],
        "domains": [],
        "templates": [],
        "lists": [],
        "contacts": [],
        "suppressions": [],
    }


def _route(
    account: dict[str, Any],
    path: str,
    query: dict[str, str],
    stuck_cursor: bool = False,
    alternating_cursor: bool = False,
) -> tuple[int, Any]:
    if path == "/api/accounts":
        return 200, account["accounts"]
    if path == "/api/domains":
        return 200, {"data": account["domains"]}
    if path == "/api/email_templates":
        return 200, account["templates"]
    if path == "/api/contacts/lists":
        return 200, account["lists"]
    if path == "/api/suppressions":
        rows = account["suppressions"]
        if email := query.get("email"):
            rows = [row for row in rows if row["email"].lower() == email.lower()]
        if (last_id := query.get("last_id")) and not stuck_cursor:
            ids = [row["id"] for row in rows]
            rows = rows[ids.index(last_id) + 1 :] if last_id in ids else []
        return 200, rows[:SUPPRESSION_PAGE_LIMIT]
    if path == "/api/contacts":
        rows = account["contacts"]
        if status := query.get("status"):
            if status not in ("subscribed", "unsubscribed"):
                return 422, {"errors": {"status": ["is not included in the list"]}}
            rows = [row for row in rows if row["status"] == status]
        per_page = min(int(query.get("per_page") or 25), CONTACT_PAGE_LIMIT)
        if stuck_cursor:
            return 200, {"data": rows[:per_page], "pagination": {"token": "stuck", "next_token": "stuck"}}
        if alternating_cursor:
            next_token: str | None = "b" if query.get("token") == "a" else "a"
            return 200, {"data": rows[:per_page], "pagination": {"token": query.get("token"), "next_token": next_token}}
        start = int(query.get("token") or 0)
        page = rows[start : start + per_page]
        next_token = str(start + per_page) if start + per_page < len(rows) else None
        return 200, {
            "data": page,
            "pagination": {"token": str(start), "prev_token": None, "next_token": next_token},
        }
    return 404, {"error": "Not found"}


class FakeMailtrapServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, state: FakeMailtrapState, port: int = 0) -> None:
        super().__init__(("127.0.0.1", port), _Handler)
        self.state = state

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def start(self) -> None:
        threading.Thread(target=self.serve_forever, daemon=True).start()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8793)
    args = parser.parse_args()
    FakeMailtrapServer(FakeMailtrapState(), args.port).serve_forever()


if __name__ == "__main__":
    main()
