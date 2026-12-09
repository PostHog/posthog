"""A local HTTP server that answers the way Braze's REST API documents, from an invented workspace.

Bodies, status codes and error messages follow the examples in Braze's OpenAPI specs at
https://www.braze.com/docs/assets/api/openapi/, such as `email_get_list_hard_bounces.yaml`. No real Braze workspace was
recorded, so where the docs are silent, such as what a drag-and-drop template answers, the fake answers a 400.

Tests start it in a thread. To drive the import by hand, run it on its own:

    python products/messaging/backend/tests/braze_fake_server.py --port 18970 --users 2000
    python products/messaging/backend/tests/braze_fake_server.py --rate-limit 3 --export-polls 2
"""

import io
import re
import json
import time
import zipfile
import argparse
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

KEY = "fake-braze-rest-key-for-tests"
# A key without the permissions Contacts and Templates need.
LIMITED_KEY = "fake-braze-rest-key-without-exports"
LIMITED_KEY_DENIES = frozenset({"users.export.segment", "templates.email.info", "subscription.groups.get"})
APNS_TOKEN = "ab" * 32
OTHER_APP_TOKEN = "cd" * 32
FCM_TOKEN = "fcm-1:APA91b-fake-registration-token"
# The permission each endpoint needs, from Braze's API basics page.
PERMISSIONS = {
    "GET /email/hard_bounces": "email.hard_bounces",
    "GET /email/unsubscribes": "email.unsubscribe",
    "GET /segments/list": "segments.list",
    "POST /users/export/segment": "users.export.segment",
    "POST /users/export/ids": "users.export.ids",
    "GET /subscription/user/status": "subscription.groups.get",
    "GET /templates/email/list": "templates.email.list",
    "GET /templates/email/info": "templates.email.info",
    "GET /content_blocks/list": "content_blocks.list",
    "GET /content_blocks/info": "content_blocks.info",
}


@dataclass(frozen=True)
class Workspace:
    users: list[dict[str, Any]] = field(default_factory=list)
    segments: list[dict[str, Any]] = field(default_factory=list)
    # The braze_ids in each segment, by segment ID.
    members: dict[str, list[str]] = field(default_factory=dict)
    # Each user's subscription group statuses, by email.
    groups: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    hard_bounces: list[dict[str, str]] = field(default_factory=list)
    unsubscribes: list[dict[str, str]] = field(default_factory=list)
    templates: list[dict[str, Any]] = field(default_factory=list)
    blocks: list[dict[str, Any]] = field(default_factory=list)


def user(
    number: int,
    email: str | None = None,
    *,
    external_id: str | None = "default",
    push_tokens: list[dict[str, Any]] | None = None,
    **fields: Any,
) -> dict[str, Any]:
    return {
        "braze_id": f"braze-{number:05d}",
        **({"external_id": f"user-{number}" if external_id == "default" else external_id} if external_id else {}),
        **({"email": email if email is not None else f"user{number}@example.com"} if email != "" else {}),
        "first_name": fields.pop("first_name", f"Name{number}"),
        "email_subscribe": fields.pop("email_subscribe", "subscribed"),
        "push_subscribe": fields.pop("push_subscribe", "opted_in"),
        "custom_attributes": fields.pop("custom_attributes", {"plan": "free"}),
        "push_tokens": push_tokens or [],
        **fields,
    }


def push_token(token: str, platform: str = "iOS", app: str = "com.example.app", **fields: Any) -> dict[str, Any]:
    # Braze's example writes the platform capitalized, as in "Android".
    return {
        "app": app,
        "platform": platform,
        "token": token,
        "device_id": f"device-{token[:6]}",
        "provisionally_opted_in": None,
        **fields,
    }


def example_workspace(users: int = 12) -> Workspace:
    """An invented workspace that touches each case the import handles."""
    people = [
        user(
            1,
            "ada@example.com",
            first_name="Ada",
            last_name="Łukasiewicz",
            home_city="Zürich",
            custom_attributes={"plan": "pro", "favourite emoji": "🦔", "tags": ["a", "b"], "nested": {"x": 1}},
            push_tokens=[
                push_token(APNS_TOKEN, notifications_enabled=True),
                push_token(FCM_TOKEN, "Android", "Example Android", notifications_enabled=True),
                push_token(OTHER_APP_TOKEN, app="com.other.app"),
                push_token('{"endpoint":"https://push.example.com/x"}', "Web", "Example Web"),
            ],
        ),
        user(
            2,
            "grace@example.com",
            first_name="Grace",
            push_tokens=[push_token(FCM_TOKEN + "-2", "Android", "x", notifications_enabled=False)],
        ),
        user(
            3,
            "left@example.com",
            email_subscribe="unsubscribed",
            push_subscribe="unsubscribed",
            push_tokens=[push_token(FCM_TOKEN + "-3", "Android", "x")],
        ),
        user(4, "", external_id="no-email-user", push_tokens=[push_token(FCM_TOKEN + "-4", "Android", "x")]),
        user(5, "noid@example.com", external_id=None, push_tokens=[push_token(FCM_TOKEN + "-5", "Android", "x")]),
        user(6, "not-an-email"),
        # Unsubscribed from push only. PostHog knows the first by an app ID, and the second only by their email.
        user(
            7,
            "pushoff@example.com",
            push_subscribe="unsubscribed",
            push_tokens=[push_token(FCM_TOKEN + "-7", "Android", "x")],
        ),
        user(
            8,
            "pushoff-new@example.com",
            push_subscribe="unsubscribed",
            push_tokens=[push_token(FCM_TOKEN + "-8", "Android", "x")],
        ),
        *(user(number) for number in range(9, users + 1)),
    ]
    everyone = [person["braze_id"] for person in people]
    # A second profile with Ada's address, in no segment, which Braze still lists with her subscription groups.
    people.append(user(900, "ada@example.com", external_id="ada-second-profile"))
    return Workspace(
        users=people,
        segments=[
            {"id": "seg-all-0000", "name": "All users", "analytics_tracking_enabled": False, "tags": []},
            {"id": "seg-vip-0001", "name": "VIP 🎉 customers", "analytics_tracking_enabled": True, "tags": ["vip"]},
            {"id": "seg-empty-02", "name": "Nobody yet", "analytics_tracking_enabled": False, "tags": []},
        ],
        members={"seg-all-0000": everyone, "seg-vip-0001": everyone[:2], "seg-empty-02": []},
        groups={
            "ada@example.com": [
                {"id": "grp-news", "name": "Product news", "channel": "email", "status": "Subscribed"},
                {"id": "grp-digest", "name": "Weekly digest", "channel": "email", "status": "Unsubscribed"},
                {"id": "grp-sms", "name": "SMS offers", "channel": "sms", "status": "Unsubscribed"},
            ],
            "grace@example.com": [
                {"id": "grp-news", "name": "Product news", "channel": "email", "status": "Unsubscribed"},
            ],
        },
        hard_bounces=[
            {"email": "bounced@example.com", "hard_bounced_at": "2024-03-01 18:22:05 +0000"},
            {"email": "Bounced.Two@Example.com", "hard_bounced_at": "2025-01-09 07:00:00 +0000"},
            {"email": "broken", "hard_bounced_at": "2025-01-09 07:00:00 +0000"},
        ],
        unsubscribes=[
            {"email": "gone@example.com", "unsubscribed_at": "2024-05-01T10:00:00Z"},
            {"email": "Left@Example.com", "unsubscribed_at": "2024-06-01T10:00:00Z"},
            # Braze reads `end_date` as midnight UTC, so a range that ends today leaves this one out.
            {"email": "today@example.com", "unsubscribed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
        ],
        templates=[
            {
                "email_template_id": "tpl-welcome-0001",
                "template_name": "Welcome 👋",
                "description": "Sent after sign up",
                "subject": "Welcome, {{${first_name} | default: 'there'}}!",
                "preheader": "Glad you're here",
                "body": (
                    "<p>Hi {{${first_name}}}, your plan is {{custom_attribute.${plan}}}.</p>"
                    "{{content_blocks.${footer}}}"
                    '<a href="{{${set_user_to_unsubscribed_url}}}">Unsubscribe</a>'
                ),
                "plaintext_body": "Hi {{${first_name}}}",
            },
            {
                "email_template_id": "tpl-receipt-0002",
                "template_name": "Receipt",
                "subject": "Order {{api_trigger_properties.${order_id}}}",
                "body": (
                    "{% connected_content https://api.example.com/orders :save order %}"
                    "<p>{{order.total}}</p>{{campaign.${name}}}{{content_blocks.${missing_block}}}"
                ),
            },
            {"email_template_id": "tpl-dnd-0003", "template_name": "Drag and drop newsletter", "drag_and_drop": True},
        ],
        blocks=[
            {
                "content_block_id": "cb-footer-01",
                "name": "footer",
                "content_type": "html",
                "content": "<footer>Sent to {{${email_address}}} {{content_blocks.${legal}}}</footer>",
            },
            {"content_block_id": "cb-legal-002", "name": "legal", "content_type": "text", "content": "© Example Inc"},
        ],
    )


class FakeBraze:
    def __init__(self, workspace: Workspace | None = None) -> None:
        self.workspace = workspace or example_workspace()
        self.requests: list[dict[str, Any]] = []
        # Responses to send instead, as (pattern of "METHOD /path", status, headers). Each is used once.
        self.failures: list[tuple[str, int, dict[str, str]]] = []
        # Every nth request gets a 429, when set.
        self.rate_limit_every: int | None = None
        # How many downloads of an export answer 403 before its file is ready.
        self.export_polls = 0
        # The workspace sends exports to its own cloud storage, so Braze returns no download link.
        self.cloud_storage = False
        # A download link to send instead of the fake's own.
        self.export_url: str | None = None
        self._exports: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None

    def __enter__(self) -> "FakeBraze":
        self.serve(0)
        return self

    def __exit__(self, *_: object) -> None:
        assert self._server is not None
        self._server.shutdown()
        self._server.server_close()

    def serve(self, port: int) -> None:
        self._server = ThreadingHTTPServer(("127.0.0.1", port), _handler(self))
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    @property
    def url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def paths(self, method: str | None = None) -> list[str]:
        return [request["path"] for request in self.requests if method is None or request["method"] == method]

    def answer(
        self, method: str, target: str, authorization: str, body: dict[str, Any]
    ) -> tuple[int, dict[str, str], bytes]:
        parts = urlsplit(target)
        path, query = parts.path, parse_qs(parts.query)
        with self._lock:
            self.requests.append({"method": method, "path": path, "query": query, "body": body, "auth": authorization})
            count = len(self.requests)
        if path.startswith("/_exports/"):
            return self._download(path.removeprefix("/_exports/"))
        for index, (pattern, status, headers) in enumerate(self.failures):
            if re.fullmatch(pattern, f"{method} {path}"):
                del self.failures[index]
                return status, headers, json.dumps({"message": "Injected failure"}).encode()
        key = authorization.removeprefix("Bearer ")
        if key not in (KEY, LIMITED_KEY):
            return _json(401, {"message": f"Invalid API key: {key}"})
        permission = PERMISSIONS.get(f"{method} {path}")
        if permission is None:
            return _json(404, {"message": "Not found"})
        if key == LIMITED_KEY and permission in LIMITED_KEY_DENIES:
            return _json(403, {"message": "Access Denied"})
        if self.rate_limit_every and count % self.rate_limit_every == 0:
            reset = str(int(time.time()) + 1)
            return (
                429,
                {"X-RateLimit-Limit": "250000", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": reset},
                json.dumps(
                    {"message": "You have exceeded your limit of 250000 requests per hour. Please try again later."}
                ).encode(),
            )
        handler = getattr(self, "_" + path.strip("/").replace("/", "_"))
        return handler(query, body)

    def _email_hard_bounces(self, query: dict[str, list[str]], _body: Any) -> tuple[int, dict[str, str], bytes]:
        return self._email_page(self.workspace.hard_bounces, query)

    def _email_unsubscribes(self, query: dict[str, list[str]], _body: Any) -> tuple[int, dict[str, str], bytes]:
        return self._email_page(self.workspace.unsubscribes, query)

    def _email_page(self, rows: list[dict[str, str]], query: dict[str, list[str]]) -> tuple[int, dict[str, str], bytes]:
        if "start_date" not in query or "end_date" not in query:
            return _json(400, {"message": "You must provide either an email or a start_date and end_date"})
        start, end = query["start_date"][0], query["end_date"][0]
        if not all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) for value in (start, end)):
            return _json(400, {"message": "Start date and end date must be in the format YYYY-MM-DD"})
        if start >= end:
            return _json(400, {"message": "The start date must be before the end date"})
        limit = int(_one(query, "limit", "100"))
        if limit > 500:
            return _json(400, {"message": "You cannot set a limit to over 500"})
        offset = int(_one(query, "offset", "0"))
        if offset < 0:
            return _json(400, {"message": "Offset must be >= 0"})
        inside = [row for row in rows if str(row.get("unsubscribed_at") or row.get("hard_bounced_at"))[:10] < end]
        return _json(200, {"emails": inside[offset : offset + limit], "message": "success"})

    def _segments_list(self, query: dict[str, list[str]], _body: Any) -> tuple[int, dict[str, str], bytes]:
        page = int(_one(query, "page", "0"))
        return _json(200, {"message": "success", "segments": self.workspace.segments[page * 100 : (page + 1) * 100]})

    def _users_export_segment(self, _query: Any, body: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
        segment_id = body.get("segment_id")
        if not segment_id:
            return _json(400, {"message": "nothing-to-export"})
        if segment_id not in self.workspace.members:
            return _json(400, {"message": "invalid-segment-id"})
        if not isinstance(body.get("fields_to_export"), list):
            return _json(400, {"message": "Invalid format of fields to export. Needs to be an array."})
        if body.get("output_format", "zip") not in ("zip", "gzip"):
            return _json(400, {"message": "Invalid file output_format"})
        export_id = f"export-{len(self._exports) + 1}"
        wanted = set(body["fields_to_export"])
        members = set(self.workspace.members[segment_id])
        rows = [
            {name: value for name, value in person.items() if name in wanted}
            for person in self.workspace.users
            if person["braze_id"] in members
        ]
        self._exports[export_id] = {"rows": rows, "polls_left": self.export_polls}
        prefix = f"bb8e2a91-c4aa-478b-b3f2-{len(self._exports):012d}-1464728599"
        # With its own cloud storage, the workspace gets no link, as in Braze's `cloud_storage` example.
        if self.cloud_storage:
            return _json(201, {"message": "success", "object_prefix": prefix})
        return _json(
            201,
            {
                "message": "success",
                "object_prefix": prefix,
                "url": self.export_url or f"{self.url}/_exports/{export_id}",
            },
        )

    def _download(self, export_id: str) -> tuple[int, dict[str, str], bytes]:
        export = self._exports.get(export_id)
        if export is None:
            return 404, {}, b"<Error><Code>NoSuchKey</Code></Error>"
        if export["polls_left"] > 0:
            export["polls_left"] -= 1
            return 403, {}, b"<Error><Code>AccessDenied</Code></Error>"
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            # Braze writes about one file per 5,000 users. Smaller parts show the import reads every file.
            for part, start in enumerate(range(0, max(len(export["rows"]), 1), 5)):
                lines = [json.dumps(row, ensure_ascii=False) for row in export["rows"][start : start + 5]]
                archive.writestr(f"{export_id}-{part}.txt", "\n".join(lines) + "\n")
        return 200, {"Content-Type": "application/zip"}, buffer.getvalue()

    def _users_export_ids(self, _query: Any, body: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
        if not isinstance(body.get("fields_to_export"), list):
            return _json(400, {"message": "Invalid format of fields to export. Needs to be an array."})
        external_ids = body.get("external_ids") or []
        if len(external_ids) > 50:
            return _json(400, {"message": "the max number of external_ids and aliases per request was exceeded"})
        braze_id = body.get("braze_id")
        if not external_ids and not braze_id:
            return _json(400, {"message": "'external_ids' or 'aliases' or 'device_id' is required"})
        wanted = set(body["fields_to_export"])
        found = [
            {name: value for name, value in person.items() if name in wanted}
            for person in self.workspace.users
            if (person.get("external_id") in external_ids) or (braze_id and person["braze_id"] == braze_id)
        ]
        known = {person.get("external_id") for person in self.workspace.users}
        return _json(
            201,
            {
                "message": "success",
                "users": found,
                "invalid_user_ids": [external_id for external_id in external_ids if external_id not in known],
            },
        )

    def _subscription_user_status(self, query: dict[str, list[str]], _body: Any) -> tuple[int, dict[str, str], bytes]:
        emails = query.get("email[]", [])
        if len(emails) > 50:
            return _json(400, {"message": "Up to 50 emails"})
        # Each user with the address is listed, and the limit counts users.
        users = [
            {
                "email": email,
                "phone": None,
                "external_id": person.get("external_id"),
                "subscription_groups": self.workspace.groups[email],
            }
            for email in emails
            if email in self.workspace.groups
            for person in self.workspace.users
            if person.get("email") == email
        ]
        limit = min(int(_one(query, "limit", "100")), 100)
        offset = int(_one(query, "offset", "0"))
        return _json(200, {"users": users[offset : offset + limit], "total_count": len(users), "message": "success"})

    def _templates_email_list(self, query: dict[str, list[str]], _body: Any) -> tuple[int, dict[str, str], bytes]:
        rows = [
            {
                "email_template_id": template["email_template_id"],
                "template_name": template["template_name"],
                "created_at": "2025-01-15T01:01:01.000Z",
                "updated_at": "2025-01-20T01:01:01.000Z",
                "tags": [],
            }
            for template in self.workspace.templates
        ]
        return self._offset_list(rows, query, "templates", "Template number limit exceeds maximum of 1000.")

    def _templates_email_info(self, query: dict[str, list[str]], _body: Any) -> tuple[int, dict[str, str], bytes]:
        template_id = _one(query, "email_template_id", "")
        template = next((t for t in self.workspace.templates if t["email_template_id"] == template_id), None)
        if template is None:
            return _json(400, {"message": "Email template ID is invalid for this App Group."})
        if template.get("drag_and_drop"):
            return _json(400, {"message": "Templates built using the drag-and-drop editor for email are not accepted."})
        return _json(
            200,
            {
                "email_template_id": template["email_template_id"],
                "template_name": template["template_name"],
                "description": template.get("description", ""),
                "subject": template.get("subject", ""),
                # Braze marks these two nullable.
                "preheader": template.get("preheader"),
                "body": template.get("body", ""),
                "plaintext_body": template.get("plaintext_body"),
                "should_inline_css": False,
                "tags": [],
                "created_at": "2025-01-15T01:01:01.000Z",
                "updated_at": "2025-01-20T01:01:01.000Z",
                "message": "success",
            },
        )

    def _content_blocks_list(self, query: dict[str, list[str]], _body: Any) -> tuple[int, dict[str, str], bytes]:
        rows = [
            {
                "content_block_id": block["content_block_id"],
                "name": block["name"],
                "content_type": block["content_type"],
                "liquid_tag": "{{content_blocks.${" + block["name"] + "}}}",
                "inclusion_count": 1,
                "created_at": "2025-01-15T01:01:01.000Z",
                "last_edited": "2025-01-20T01:01:01.000Z",
                "tags": [],
            }
            for block in self.workspace.blocks
        ]
        return self._offset_list(rows, query, "content_blocks", "Content Block number limit exceeds maximum of 1000.")

    def _content_blocks_info(self, query: dict[str, list[str]], _body: Any) -> tuple[int, dict[str, str], bytes]:
        block_id = _one(query, "content_block_id", "")
        block = next((b for b in self.workspace.blocks if b["content_block_id"] == block_id), None)
        if block is None:
            return _json(400, {"message": "Content Block ID is invalid for this workspace"})
        return _json(
            200,
            {
                "content_block_id": block["content_block_id"],
                "name": block["name"],
                "content": block["content"],
                "description": "",
                "content_type": block["content_type"],
                "tags": [],
                "created_at": "2025-01-15T01:01:01.000Z",
                "last_edited": "2025-01-20T01:01:01.000Z",
                "inclusion_count": 1,
                "inclusion_data": [],
                "message": "success",
            },
        )

    def _offset_list(
        self, rows: list[dict[str, Any]], query: dict[str, list[str]], key: str, too_many: str
    ) -> tuple[int, dict[str, str], bytes]:
        limit = int(_one(query, "limit", "100"))
        if limit > 1000:
            return _json(400, {"message": too_many})
        offset = _one(query, "offset", "")
        if offset and int(offset) < 1:
            return _json(400, {"message": "Offset must be greater than 0."})
        page = rows[int(offset or 0) :][:limit]
        # `count` is the number of rows on this page, not in the whole list.
        return _json(200, {"count": len(page), key: page, "message": "success"})


def _one(query: dict[str, list[str]], name: str, default: str) -> str:
    return query.get(name, [default])[0]


def _json(status: int, body: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
    return status, {"Content-Type": "application/json"}, json.dumps(body, ensure_ascii=False).encode()


def _handler(fake: FakeBraze) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _respond(self, method: str) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            body = json.loads(raw) if raw else {}
            status, headers, payload = fake.answer(method, self.path, self.headers.get("Authorization", ""), body)
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            self._respond("GET")

        def do_POST(self) -> None:
            self._respond("POST")

        def log_message(self, *_: Any) -> None:
            pass

    return Handler


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=18970)
    parser.add_argument("--users", type=int, default=12)
    parser.add_argument("--rate-limit", type=int, default=0, help="Answer every nth request with a 429.")
    parser.add_argument("--export-polls", type=int, default=0, help="Downloads that answer 403 before a file is ready.")
    parser.add_argument("--cloud-storage", action="store_true", help="Return no download link, like Braze with S3.")
    args = parser.parse_args()
    fake = FakeBraze(example_workspace(args.users))
    fake.rate_limit_every = args.rate_limit or None
    fake.export_polls = args.export_polls
    fake.cloud_storage = args.cloud_storage
    fake.serve(args.port)
    print(f"Fake Braze on {fake.url}, keys {KEY} and {LIMITED_KEY}")  # noqa: T201
    threading.Event().wait()
