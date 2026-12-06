import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

import jwt
import requests
from parameterized import parameterized

from posthog.models.utils import UUIDT
from posthog.plugins.plugin_server_api import (
    WORKFLOWS_IN_FLIGHT_COUNT_JWT_PURPOSES,
    WORKFLOWS_MANUAL_RUN_JWT_PURPOSE,
    WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_PURPOSE,
    create_hog_flow_manual_invocation,
    get_hog_flow_in_flight_count,
    get_hog_function_status,
    prepare_transactional_email_attachment_uploads,
    send_accepted_transactional_email,
    send_transactional_email,
    validate_messaging_preferences_token,
)

VALID_TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJ0ZWFtX2lkIjoxLCJpZGVudGlmaWVyIjoiYUBiLmNvbSJ9.c2ln"


class TestValidateMessagingPreferencesToken(SimpleTestCase):
    @parameterized.expand(
        [
            ("path_traversal", "../../hog_functions/states?teamId=1"),
            ("leading_slash", "/api/hog_functions/states"),
            ("query_injection", "x?teamId=1"),
            ("fragment", "x#frag"),
            ("empty", ""),
            ("not_a_jwt", "just-one-segment"),
        ]
    )
    @patch("posthog.plugins.plugin_server_api.internal_requests")
    def test_malformed_token_never_calls_cdp(self, _name, token, mock_internal_requests):
        response = validate_messaging_preferences_token(token)

        mock_internal_requests.get.assert_not_called()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"error": "Invalid recipient token"})

    @patch("posthog.plugins.plugin_server_api.internal_requests")
    def test_valid_token_calls_cdp_at_unaltered_path(self, mock_internal_requests):
        validate_messaging_preferences_token(VALID_TOKEN)

        mock_internal_requests.get.assert_called_once()
        called_url = mock_internal_requests.get.call_args.args[0]
        self.assertTrue(called_url.endswith(f"/api/messaging/validate_preferences_token/{VALID_TOKEN}"))


@override_settings(WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRETS=["test-transactional-email-key"])
class TestTransactionalEmailTokens(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "template_send",
                lambda: send_transactional_email(7, "flow-1", {"to": "user@example.com"}),
                "/api/projects/7/hog_flows/flow-1/transactional_email",
                "flow-1",
                None,
            ),
            (
                "code_send",
                lambda: send_accepted_transactional_email(7, "flow-1", {"to": "user@example.com"}),
                "/api/projects/7/hog_flows/flow-1/transactional_email/send",
                "flow-1",
                "code_send",
            ),
            (
                "attachment_upload",
                lambda: prepare_transactional_email_attachment_uploads(7, {"files": []}),
                "/api/projects/7/transactional_email/attachments/uploads",
                None,
                "attachment_upload",
            ),
        ]
    )
    @patch("posthog.plugins.plugin_server_api.internal_requests")
    def test_mints_a_token_only_its_own_route_accepts(
        self, _name, request, path, hog_flow_id, kind, mock_internal_requests
    ):
        request()

        url, headers = (
            mock_internal_requests.post.call_args.args[0],
            mock_internal_requests.post.call_args.kwargs["headers"],
        )
        claims = WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_PURPOSE.verify(headers["Authorization"].removeprefix("Bearer "))
        self.assertTrue(url.endswith(path))
        self.assertEqual((claims["team_id"], claims.get("hog_flow_id"), claims.get("kind")), (7, hog_flow_id, kind))

    @patch("posthog.plugins.plugin_server_api.internal_requests")
    def test_a_code_send_posts_text_outside_ascii_as_utf8(self, mock_internal_requests):
        payload = {"send": {"content": {"subject": "注文", "html": "<p>注文 🎉</p>"}}}

        send_accepted_transactional_email(7, "flow-1", payload)

        body = mock_internal_requests.post.call_args.kwargs["data"]
        self.assertEqual(json.loads(body), payload)
        self.assertIn("<p>注文 🎉</p>".encode(), body)


@override_settings(WORKFLOWS_CANCEL_JWT_SECRETS=["test-manual-run-key"])
class TestManualRunToken(SimpleTestCase):
    @patch("posthog.plugins.plugin_server_api.internal_requests")
    def test_mints_a_token_bound_to_the_user_it_runs_for(self, mock_internal_requests):
        create_hog_flow_manual_invocation(7, "flow-1", "user@example.com", {"name": "Ada"})

        url, kwargs = mock_internal_requests.post.call_args.args[0], mock_internal_requests.post.call_args.kwargs
        claims = WORKFLOWS_MANUAL_RUN_JWT_PURPOSE.verify(kwargs["headers"]["Authorization"].removeprefix("Bearer "))
        self.assertTrue(url.endswith("/api/projects/7/hog_flows/flow-1/manual_invocations"))
        self.assertEqual(
            (claims["team_id"], claims["hog_flow_id"], claims["user_id"]), (7, "flow-1", "user@example.com")
        )
        self.assertEqual(kwargs["json"], {"user_id": "user@example.com", "variables": {"name": "Ada"}})


class TestInFlightCountToken(SimpleTestCase):
    @parameterized.expand(
        [
            ("web, both keys", ["test-cancel-key"], ["test-reschedule-key"], 0),
            ("celery worker, reschedule key only", [], ["test-reschedule-key"], 1),
        ]
    )
    @patch("posthog.plugins.plugin_server_api.internal_requests")
    def test_signs_with_the_key_the_tier_holds(
        self, _name, cancel_keys, reschedule_keys, signer, mock_internal_requests
    ):
        with override_settings(
            WORKFLOWS_CANCEL_JWT_SECRETS=cancel_keys, WORKFLOWS_RESCHEDULE_JWT_SECRETS=reschedule_keys
        ):
            get_hog_flow_in_flight_count(7, "flow-1")
            headers = mock_internal_requests.get.call_args.kwargs["headers"]
            claims = WORKFLOWS_IN_FLIGHT_COUNT_JWT_PURPOSES[signer].verify(
                headers["Authorization"].removeprefix("Bearer ")
            )

        self.assertEqual((claims["team_id"], claims["hog_flow_id"]), (7, "flow-1"))
        self.assertEqual(list(headers), ["Authorization"])

    @patch("posthog.plugins.plugin_server_api.internal_requests")
    def test_refuses_without_a_key_instead_of_falling_back_to_the_shared_secret(self, mock_internal_requests):
        with override_settings(WORKFLOWS_CANCEL_JWT_SECRETS=[], WORKFLOWS_RESCHEDULE_JWT_SECRETS=[]):
            with self.assertRaises(RuntimeError):
                get_hog_flow_in_flight_count(7, "flow-1")
        mock_internal_requests.get.assert_not_called()


CODE_SEND = {
    "to": "user@example.com",
    "distinct_id": "user@example.com",
    "variables": {},
    "send": {
        "content": {"subject": "Your code", "html": "<p>123456</p>"},
        "tracking": {"captureEngagement": True},
    },
}


def _is_a_code_send_cdp_api_accepts(path: str, authorization: str, body: bytes) -> bool:
    scheme, _, token = authorization.partition(" ")
    if scheme != "Bearer":
        return False
    try:
        claims = WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_PURPOSE.verify(token)
        sent = json.loads(body)
    except (jwt.PyJWTError, ValueError):
        return False
    return (
        isinstance(claims["team_id"], int)
        and path == f"/api/projects/{claims['team_id']}/hog_flows/{claims.get('hog_flow_id')}/transactional_email/send"
        and claims.get("kind") == "code_send"
        and sent == CODE_SEND
    )


def _start_cdp_api(
    received: list[str],
    connections: list[int],
    *,
    closes_a_connection_when_its_next_request_arrives: bool = False,
    loses_the_answer_to_a_write: bool = False,
) -> ThreadingHTTPServer:
    class CdpApi(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def handle(self) -> None:
            connections.append(self.client_address[1])
            if not closes_a_connection_when_its_next_request_arrives:
                return super().handle()
            self.handle_one_request()
            self.rfile.readline()

        def do_GET(self) -> None:
            received.append(f"GET {self.path}")
            if "/api/messaging/validate_preferences_token/" in self.path:
                self._answer(400, {"error": "Invalid or expired token"})
            else:
                self._answer(200, {})

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            media_type = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
            if media_type != "application/json" or not _is_a_code_send_cdp_api_accepts(
                self.path, self.headers.get("Authorization", ""), body
            ):
                self._answer(400, {"error": "Invalid send"})
                return
            received.append(f"POST {self.path}")
            if loses_the_answer_to_a_write:
                self.close_connection = True
                return
            self._answer(202, {})

        def _answer(self, status: int, body: dict) -> None:
            content = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), CdpApi)
    server.daemon_threads = True
    server.block_on_close = False
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@override_settings(WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRETS=["test-transactional-email-key"])
class TestCdpApiConnections(SimpleTestCase):
    def _start(self, received: list[str], connections: list[int], **behaviour: bool) -> str:
        server = _start_cdp_api(received, connections, **behaviour)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def test_a_send_never_goes_out_on_a_connection_cdp_api_is_closing(self):
        received: list[str] = []
        function_id = UUIDT()
        hog_flow_id = str(UUIDT())
        url = self._start(received, [], closes_a_connection_when_its_next_request_arrives=True)

        with patch("posthog.plugins.plugin_server_api.CDP_API_URL", url):
            statuses = [
                get_hog_function_status(7, function_id).status_code,
                send_accepted_transactional_email(7, hog_flow_id, CODE_SEND).status_code,
                send_accepted_transactional_email(7, hog_flow_id, CODE_SEND).status_code,
            ]

        self.assertEqual(statuses, [200, 202, 202])
        self.assertEqual(
            received,
            [
                f"GET /api/projects/7/hog_functions/{function_id}/status",
                f"POST /api/projects/7/hog_flows/{hog_flow_id}/transactional_email/send",
                f"POST /api/projects/7/hog_flows/{hog_flow_id}/transactional_email/send",
            ],
        )

    def test_token_checks_share_one_connection(self):
        received: list[str] = []
        connections: list[int] = []
        url = self._start(received, connections)

        with patch("posthog.plugins.plugin_server_api.CDP_API_URL", url):
            answers = [validate_messaging_preferences_token(VALID_TOKEN) for _ in range(3)]

        self.assertEqual(
            [(answer.status_code, answer.json()) for answer in answers],
            [(400, {"error": "Invalid or expired token"})] * 3,
        )
        self.assertEqual(received, [f"GET /api/messaging/validate_preferences_token/{VALID_TOKEN}"] * 3)
        self.assertEqual(len(connections), 1)

    def test_a_send_whose_answer_is_lost_goes_out_once(self):
        received: list[str] = []
        hog_flow_id = str(UUIDT())
        url = self._start(received, [], loses_the_answer_to_a_write=True)

        with patch("posthog.plugins.plugin_server_api.CDP_API_URL", url):
            with self.assertRaises(requests.ConnectionError):
                send_accepted_transactional_email(7, hog_flow_id, CODE_SEND)

        self.assertEqual(received, [f"POST /api/projects/7/hog_flows/{hog_flow_id}/transactional_email/send"])
