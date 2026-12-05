import json
import socket
import threading

from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from parameterized import parameterized

from posthog.plugins.plugin_server_api import (
    WORKFLOWS_MANUAL_RUN_JWT_PURPOSE,
    WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_PURPOSE,
    create_hog_flow_manual_invocation,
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


def _read_request(conn: socket.socket) -> bytes:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(65536)
        if not chunk:
            return data
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    length = next(
        (int(line.split(b":", 1)[1]) for line in head.lower().split(b"\r\n") if line.startswith(b"content-length:")),
        0,
    )
    while len(body) < length:
        body += conn.recv(65536)
    return head


def _close_each_connection_as_its_next_request_arrives(listener: socket.socket) -> None:
    def answer(conn: socket.socket) -> None:
        with conn:
            _read_request(conn)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}")
            _read_request(conn)

    while True:
        try:
            conn, _ = listener.accept()
        except OSError:
            return
        threading.Thread(target=answer, args=(conn,), daemon=True).start()


@override_settings(WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRETS=["test-transactional-email-key"])
class TestCdpApiConnections(SimpleTestCase):
    def test_a_call_never_goes_out_on_a_connection_cdp_api_is_closing(self):
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)
        threading.Thread(
            target=_close_each_connection_as_its_next_request_arrives, args=(listener,), daemon=True
        ).start()

        with patch("posthog.plugins.plugin_server_api.CDP_API_URL", f"http://127.0.0.1:{listener.getsockname()[1]}"):
            statuses = [
                get_hog_function_status(7, "function-1").status_code,
                send_accepted_transactional_email(7, "flow-1", {"to": "user@example.com"}).status_code,
                get_hog_function_status(7, "function-1").status_code,
            ]

        self.assertEqual(statuses, [200, 200, 200])
