"""A local HTTP server that answers the way Brevo's API v3 reference describes, from invented data.

Written from https://developers.brevo.com/reference: the account, sender domains, transactional templates, email
campaigns, contacts, attributes, lists, consent groups and blocked contacts pages, and the limits and rate limit
headers on https://developers.brevo.com/docs/api-limits. Nothing here has been compared with a real account.

Tests start it in a thread and point `posthog.egress.brevo.transport._API_URL` at it. To drive the import by hand, run
it on its own and patch that constant the same way in the worker:

    python products/messaging/backend/tests/brevo_fake_server.py --port 18960 --contacts 2500

`POST /__control/fail` queues failures, `GET /__control/requests` lists what arrived, `POST /__control/data` replaces
the account, and `POST /__control/reset` clears failures and requests. They exist only here.
"""

import re
import json
import argparse
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

API_KEY = "xkeysib-" + "0123456789abcdef" * 4 + "-InventedKey00001"
# The documented largest `limit` for each list. A larger one gets a 400, as Brevo's reference says.
MAX_LIMITS = {
    "/contacts": 1000,
    "/contacts/lists": 50,
    "/contacts/consent-groups": 50,
    "/smtp/blockedContacts": 100,
    "/smtp/templates": 1000,
    "/emailCampaigns": 100,
}
RATE_LIMIT = 100


def invented_account(contacts: int = 6) -> dict[str, Any]:
    """An invented account that touches every branch the import has: a hard bounce and an unsubscribe for the same
    address, a contact on two lists, a list someone left, unicode, a category attribute and a multiple-choice one."""
    rows: list[dict[str, Any]] = [
        {
            "id": 1,
            "email": "ada@example.com",
            "emailBlacklisted": False,
            "smsBlacklisted": False,
            "createdAt": "2026-01-02T10:00:00.000+01:00",
            "modifiedAt": "2026-01-02T10:00:00.000+01:00",
            "listIds": [2, 3],
            "attributes": {"FIRSTNAME": "Ada", "LASTNAME": "Lovelace", "PLAN": 2, "INTERESTS": ["news", "tips"]},
        },
        {
            "id": 2,
            "email": "Zoe.Unicode@example.com",
            "emailBlacklisted": False,
            "smsBlacklisted": False,
            "createdAt": "2026-01-03T10:00:00.000+01:00",
            "modifiedAt": "2026-01-03T10:00:00.000+01:00",
            "listIds": [2],
            "listUnsubscribed": [3],
            "attributes": {"PRENOM": "Zoë 🌸", "NOM": "Ünïcode", "COMPANY": "Ünïcode GmbH"},
            "consentGroups": [{"id": 11, "status": "unsubscribed"}, {"id": 12, "status": "subscribed"}],
        },
        {
            "id": 3,
            "email": "blocked@example.com",
            "emailBlacklisted": True,
            "smsBlacklisted": False,
            "createdAt": "2026-01-04T10:00:00.000+01:00",
            "modifiedAt": "2026-01-04T10:00:00.000+01:00",
            "listIds": [2],
            "attributes": {"FIRSTNAME": "Blocked"},
        },
        {
            "id": 4,
            "email": "not-an-email",
            "emailBlacklisted": False,
            "smsBlacklisted": False,
            "createdAt": "2026-01-05T10:00:00.000+01:00",
            "modifiedAt": "2026-01-05T10:00:00.000+01:00",
            "listIds": [],
            "attributes": {},
        },
        {
            "id": 5,
            "email": "ADA@example.com",
            "emailBlacklisted": False,
            "smsBlacklisted": False,
            "createdAt": "2026-01-06T10:00:00.000+01:00",
            "modifiedAt": "2026-01-06T10:00:00.000+01:00",
            "listIds": [3],
            "attributes": {"COMPANY": "Analytical Engines"},
        },
        {
            "id": 6,
            "email": "sms-only@example.com",
            "emailBlacklisted": False,
            "smsBlacklisted": True,
            "createdAt": "2026-01-07T10:00:00.000+01:00",
            "modifiedAt": "2026-01-07T10:00:00.000+01:00",
            "listIds": [],
            "attributes": {"SMS": "+15555550100", "LOYALTY_POINTS": 120},
        },
    ]
    for index in range(len(rows), contacts):
        rows.append(
            {
                "id": index + 1,
                "email": f"person{index + 1}@example.com",
                "emailBlacklisted": index % 50 == 0,
                "smsBlacklisted": False,
                "createdAt": "2026-02-01T10:00:00.000+01:00",
                "modifiedAt": "2026-02-01T10:00:00.000+01:00",
                "listIds": [2] if index % 2 else [3],
                "attributes": {"FIRSTNAME": f"Person {index + 1}"},
            }
        )
    return {
        "account": {
            "organization_id": "org-invented-1",
            "user_id": 9001,
            "email": "owner@example.com",
            "companyName": "Invented Coffee Co",
            "firstName": "Owner",
            "lastName": "Invented",
            "plan": [{"type": "free", "credits": 300, "creditsType": "sendLimit"}],
        },
        "domains": [
            {"id": "d1", "domain_name": "mail.example.com", "authenticated": True, "verified": True, "ip": None},
            {"id": "d2", "domain_name": "pending.example.org", "authenticated": False, "verified": False, "ip": None},
        ],
        "attributes": [
            {"name": "FIRSTNAME", "category": "normal", "type": "text"},
            {"name": "LASTNAME", "category": "normal", "type": "text"},
            {"name": "PRENOM", "category": "normal", "type": "text"},
            {"name": "NOM", "category": "normal", "type": "text"},
            {"name": "COMPANY", "category": "normal", "type": "text"},
            {"name": "SMS", "category": "normal", "type": "text"},
            {
                "name": "PLAN",
                "category": "category",
                "type": "text",
                "enumeration": [{"value": 1, "label": "Free"}, {"value": 2, "label": "Pro"}],
            },
            {
                "name": "DOUBLE_OPT-IN",
                "category": "category",
                "type": "text",
                "enumeration": [{"value": 1, "label": "Yes"}, {"value": 2, "label": "No"}],
            },
            {"name": "INTERESTS", "category": "normal", "type": "multiple-choice"},
            {"name": "LOYALTY_POINTS", "category": "calculated", "type": "float"},
        ],
        "lists": [
            {"id": 2, "name": "Newsletter", "folderId": 1, "uniqueSubscribers": 3},
            {"id": 3, "name": "Beta testers ☕", "folderId": 1, "uniqueSubscribers": 2},
        ],
        "consent_groups": [
            {
                "id": 11,
                "name": "Product updates",
                "signupMode": "automatic",
                "contactsCount": 2,
                "isDefault": False,
                "description": "News about new features",
            },
            {"id": 12, "name": "Events", "signupMode": "manual", "contactsCount": 1, "isDefault": False},
        ],
        "consent_groups_enabled": True,
        "contacts": rows,
        "blocked": [
            {
                "email": "bounced@example.com",
                "senderEmail": "hello@mail.example.com",
                "reason": {"code": "hardBounce", "message": "Hard bounce"},
                "blockedAt": "2026-03-01T09:00:00.000+01:00",
            },
            {
                "email": "bounced@example.com",
                "senderEmail": "billing@mail.example.com",
                "reason": {"code": "adminBlocked", "message": "Admin blocked"},
                "blockedAt": "2026-03-02T09:00:00.000+01:00",
            },
            {
                "email": "spam@example.com",
                "senderEmail": None,
                "reason": {"code": "contactFlaggedAsSpam", "message": "Spam"},
                "blockedAt": "2026-03-03T09:00:00.000+01:00",
            },
            {
                "email": "Left@Example.com",
                "senderEmail": None,
                "reason": {"code": "unsubscribedViaEmail", "message": "Unsubscribed"},
                "blockedAt": "2026-03-04T09:00:00.000+01:00",
            },
            {
                "email": "manual@example.com",
                "senderEmail": None,
                "reason": {"code": "adminBlocked", "message": "Admin blocked"},
                "blockedAt": "2026-03-05T09:00:00.000+01:00",
            },
            {
                "email": "broken",
                "senderEmail": None,
                "reason": {"code": "hardBounce", "message": "Hard bounce"},
                "blockedAt": "2026-03-06T09:00:00.000+01:00",
            },
        ],
        "templates": [
            {
                "id": 7,
                "name": "Order shipped",
                "subject": "Your order {{ params.ORDER_ID }} is on its way",
                "isActive": True,
                "testSent": True,
                "sender": {"name": "Invented Coffee", "email": "orders@mail.example.com", "id": "1"},
                "replyTo": "support@mail.example.com",
                "toField": "{{ contact.FIRSTNAME }}",
                "tag": "orders",
                "htmlContent": (
                    '<p>Hi {{ contact.FIRSTNAME | default:"there" }},</p>'
                    '<p>Track it <a href="{{ params.TRACKING_URL }}">here</a>.</p>'
                    '{% if contact.PLAN == "Pro" %}<p>Free shipping, as always.</p>{% endif %}'
                    '<p><a href="{{ unsubscribe }}">Unsubscribe</a></p>'
                ),
                "createdAt": "2026-01-10T10:00:00.000+01:00",
                "modifiedAt": "2026-01-11T10:00:00.000+01:00",
            },
            {
                "id": 8,
                "name": "Weekly picks 🌟",
                "subject": "Picks for {{ contact.FIRSTNAME }}",
                "isActive": False,
                "testSent": False,
                "sender": {"name": "Somebody", "email": "news@unknown.example.net", "id": "2"},
                "replyTo": "",
                "toField": "",
                "tag": "",
                "htmlContent": (
                    "<ul>{% for item in params.items %}<li>{{ item.name }}</li>{% endfor %}</ul>"
                    '<a href="{{ mirror }}">View online</a> <a href="{{ update_profile }}">Preferences</a>'
                ),
                "createdAt": "2026-01-12T10:00:00.000+01:00",
                "modifiedAt": "2026-01-12T10:00:00.000+01:00",
            },
            {
                "id": 9,
                "name": "Empty draft",
                "subject": "",
                "isActive": False,
                "testSent": False,
                "sender": {},
                "replyTo": "",
                "toField": "",
                "tag": "",
                "htmlContent": "",
                "createdAt": "2026-01-13T10:00:00.000+01:00",
                "modifiedAt": "2026-01-13T10:00:00.000+01:00",
            },
        ],
        "campaigns": [
            {
                "id": 31,
                "name": "Spring launch",
                "type": "classic",
                "status": "draft",
                "subject": "Spring is here, {{ contact.FIRSTNAME }}",
                "previewText": "New beans for {{ contact.FIRSTNAME }}",
                "sender": {"name": "Invented Coffee", "email": "news@mail.example.com", "id": 1},
                "replyTo": "news@mail.example.com",
                "htmlContent": "<h1>Spring</h1><p>{{ contact.COMPANY }}</p>",
                "recipients": {"lists": [2], "exclusionLists": []},
                "createdAt": "2026-03-10T10:00:00.000+01:00",
                "modifiedAt": "2026-03-10T10:00:00.000+01:00",
            },
            {
                "id": 32,
                "name": "Winter sale",
                "type": "classic",
                "status": "sent",
                "abTesting": True,
                "subjectA": "Winter sale: A",
                "subjectB": "Winter sale: B",
                "sender": {"name": "Invented Coffee", "email": "news@mail.example.com", "id": 1},
                "htmlContent": "<p>Sale</p>",
                "recipients": {"lists": [2], "exclusionLists": []},
                "sentDate": "2025-01-10T10:00:00.000+01:00",
                "createdAt": "2025-01-01T10:00:00.000+01:00",
                "modifiedAt": "2025-01-10T10:00:00.000+01:00",
            },
        ],
    }


class FakeBrevo:
    def __init__(self, data: dict[str, Any] | None = None) -> None:
        self.data = data if data is not None else invented_account()
        self.requests: list[dict[str, Any]] = []
        self.failures: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def fail(
        self,
        path_pattern: str,
        status: int,
        times: int = 1,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        skip: int = 0,
    ) -> None:
        with self._lock:
            self.failures.append(
                {
                    "pattern": path_pattern,
                    "status": status,
                    "times": times,
                    "skip": skip,
                    "body": body if body is not None else {"code": "invented_failure", "message": f"Failure {status}"},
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
                    if failure["skip"] > 0:
                        failure["skip"] -= 1
                        return None
                    failure["times"] -= 1
                    return failure
        return None

    def answer(self, method: str, target: str, headers: Any) -> tuple[int, Any, dict[str, str]]:
        parsed = urlparse(target)
        path = parsed.path.removeprefix("/v3")
        query = {key: values[-1] for key, values in parse_qs(parsed.query).items()}
        with self._lock:
            self.requests.append(
                {
                    "method": method,
                    "path": path,
                    "query": query,
                    "has_key": bool(headers.get("api-key")),
                    "accept": headers.get("Accept"),
                }
            )
        limit_headers = {
            "x-sib-ratelimit-limit": str(RATE_LIMIT),
            "x-sib-ratelimit-remaining": str(RATE_LIMIT - 1),
            "x-sib-ratelimit-reset": "30",
        }
        if headers.get("api-key") != API_KEY:
            return 401, {"code": "unauthorized", "message": "Key not found"}, {}
        if failure := self._take_failure(path):
            return failure["status"], failure["body"], {**limit_headers, **failure["headers"]}
        if method != "GET":
            return 405, {"code": "method_not_allowed", "message": "Only reads here"}, limit_headers
        status, body = self._route(path, query)
        return status, body, limit_headers

    def _route(self, path: str, query: dict[str, str]) -> tuple[int, Any]:
        data = self.data
        if path in MAX_LIMITS:
            try:
                limit = int(query.get("limit", "50"))
                offset = int(query.get("offset", "0"))
            except ValueError:
                return 400, {"code": "invalid_parameter", "message": "limit and offset must be numbers"}
            if limit > MAX_LIMITS[path] or limit < 0 or offset < 0:
                return 400, {"code": "out_of_range", "message": f"Limit exceeds max value of {MAX_LIMITS[path]}"}
        if path == "/account":
            return 200, data["account"]
        if path == "/senders/domains":
            return 200, {"domains": data["domains"], "count": len(data["domains"]), "current_page": 1, "total_pages": 1}
        if path == "/contacts/attributes":
            return 200, {"attributes": data["attributes"]}
        if path == "/contacts":
            return 200, _page("contacts", data["contacts"], query)
        if path == "/contacts/lists":
            return 200, _page("lists", data["lists"], query)
        if path == "/contacts/consent-groups":
            if not data.get("consent_groups_enabled", True):
                return 403, {"code": "CONSENT_GROUP_NOT_ENABLED", "message": "Consent groups are not enabled"}
            page = _page("consentGroups", data["consent_groups"], query)
            return 200, {
                "consentGroups": page["consentGroups"],
                "total": page["count"],
                "limit": int(query.get("limit", "10")),
                "offset": int(query.get("offset", "0")),
            }
        if path == "/smtp/blockedContacts":
            return 200, _page("contacts", data["blocked"], query)
        if path == "/smtp/blockedDomains":
            return 200, {"domains": data.get("blocked_domains", [])}
        if path == "/smtp/templates":
            templates = data["templates"]
            if "templateStatus" in query:
                templates = [t for t in templates if t["isActive"] == (query["templateStatus"] == "true")]
            if not templates:
                # Brevo answers an empty list with no templates key, which the client must read as empty.
                return 200, {"count": 0}
            return 200, _page("templates", templates, query)
        if path == "/emailCampaigns":
            campaigns = [c for c in data["campaigns"] if "type" not in query or c["type"] == query["type"]]
            return 200, _page("campaigns", campaigns, query)
        if match := re.fullmatch(r"/senders/domains/(.+)", path):
            name = unquote(match.group(1))
            if not any(domain["domain_name"] == name for domain in data["domains"]):
                return 404, {"code": "document_not_found", "message": "Domain does not exist"}
        return 404, {"code": "document_not_found", "message": "Not found"}


def _page(key: str, rows: list[dict[str, Any]], query: dict[str, str]) -> dict[str, Any]:
    limit = int(query.get("limit", "50"))
    offset = int(query.get("offset", "0"))
    ordered = rows if query.get("sort", "desc") == "asc" else list(reversed(rows))
    return {key: ordered[offset : offset + limit], "count": len(rows)}


def start_server(fake: FakeBrevo, port: int = 0) -> ThreadingHTTPServer:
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

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=18960)
    parser.add_argument("--contacts", type=int, default=6)
    args = parser.parse_args()
    start_server(FakeBrevo(invented_account(args.contacts)), args.port)
    threading.Event().wait()
