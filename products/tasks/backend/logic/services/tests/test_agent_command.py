import socket

import pytest
from unittest.mock import MagicMock, patch

from django.test import override_settings

import requests

from products.tasks.backend.logic.services.agent_command import (
    CONTENT_BLOCK_USER_ERROR,
    REFRESH_SESSION_METHOD,
    REFRESH_TIMEOUT_SECONDS,
    TEMPORARY_DNS_FAILURE_ERROR,
    CommandResult,
    _build_request_args,
    sandbox_transport_token,
    send_agent_command,
    send_cancel,
    send_refresh_session,
    send_user_message,
    user_facing_agent_error,
    validate_sandbox_url,
)


class TestValidateSandboxUrl:
    @pytest.mark.parametrize("cloud", [True, False])
    @patch("products.tasks.backend.logic.services.agent_command.socket.getaddrinfo")
    def test_a_listed_out_of_band_host_is_refused_on_cloud_only(self, mock_getaddrinfo, cloud):
        with patch("products.tasks.backend.logic.services.agent_command.is_cloud", return_value=cloud):
            error = validate_sandbox_url("https://abc.oast.live")

        assert mock_getaddrinfo.called is not cloud
        assert (error == "Host is not allowed") is cloud

    @pytest.mark.parametrize(
        "url,expected_error",
        [
            ("https://sandbox.modal.run/rpc", None),
            ("https://some-host.example.com:8080/api", None),
            ("http://sandbox.modal.run/rpc", "Scheme 'http' not allowed"),
            ("ftp://sandbox.modal.run/rpc", "Scheme 'ftp' not allowed"),
            ("", "Scheme '' not allowed"),
            ("https://", "No hostname in URL"),
        ],
        ids=[
            "valid_https",
            "valid_https_with_port",
            "rejected_http",
            "rejected_ftp",
            "rejected_empty",
            "rejected_no_host",
        ],
    )
    @patch(
        "products.tasks.backend.logic.services.agent_command.socket.getaddrinfo",
        return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
    )
    def test_scheme_and_host_validation(self, _mock_getaddrinfo, url: str, expected_error: str | None):
        result = validate_sandbox_url(url)

        if expected_error is None:
            assert result is None
        else:
            assert result is not None
            assert expected_error in result

    @pytest.mark.parametrize(
        "hostname",
        [
            "127.0.0.1",
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.1",
        ],
        ids=["loopback", "class_a_private", "class_b_private", "class_c_private"],
    )
    @patch("products.tasks.backend.logic.services.agent_command.socket.getaddrinfo")
    def test_ssrf_blocked_private_ips(self, mock_getaddrinfo, hostname):
        mock_getaddrinfo.return_value = [
            (2, 1, 6, "", (hostname, 443)),
        ]
        result = validate_sandbox_url(f"https://{hostname}/rpc")
        assert result is not None
        assert "blocked range" in result

    @pytest.mark.parametrize(
        "url,allowed",
        [
            ("https://hogland.example.com/v1/hogboxes/box-abc/proxy/8080", True),
            ("https://hogland.example.com:8443/v1/hogboxes/box-abc/proxy/8080", False),
            ("https://hogland.attacker.example.com/v1/hogboxes/box-abc/proxy/8080", False),
        ],
        ids=["configured_origin", "wrong_port", "wrong_host"],
    )
    @override_settings(HOGLAND_API_URL="https://hogland.example.com")
    @patch("products.tasks.backend.logic.services.agent_command.socket.getaddrinfo")
    def test_configured_hogland_origin_is_exempt_from_private_ip_block(self, mock_getaddrinfo, url, allowed):
        mock_getaddrinfo.return_value = [
            (2, 1, 6, "", ("10.0.0.5", 443)),
        ]
        result = validate_sandbox_url(url)
        if allowed:
            assert result is None
        else:
            assert result is not None
            assert "blocked range" in result

    @patch("products.tasks.backend.logic.services.agent_command.socket.getaddrinfo")
    def test_ssrf_allows_public_ip(self, mock_getaddrinfo):
        mock_getaddrinfo.return_value = [
            (2, 1, 6, "", ("52.1.2.3", 443)),
        ]
        result = validate_sandbox_url("https://public-host.example.com/rpc")
        assert result is None

    @override_settings(DEBUG=True)
    @patch("products.tasks.backend.logic.services.agent_command.socket.getaddrinfo")
    def test_localhost_http_allowed_in_debug(self, mock_getaddrinfo):
        result = validate_sandbox_url("http://localhost:1234/command")
        assert result is None
        mock_getaddrinfo.assert_not_called()

    @override_settings(DEBUG=True)
    @patch("products.tasks.backend.logic.services.agent_command.socket.getaddrinfo")
    def test_loopback_http_allowed_in_debug(self, mock_getaddrinfo):
        result = validate_sandbox_url("http://127.0.0.1:1234/command")
        assert result is None
        mock_getaddrinfo.assert_not_called()

    @override_settings(DEBUG=True)
    def test_non_local_http_still_blocked_in_debug(self):
        result = validate_sandbox_url("http://sandbox.modal.run/rpc")
        assert result is not None
        assert "Scheme 'http' not allowed" in result

    @override_settings(DEBUG=False)
    def test_localhost_http_blocked_outside_debug(self):
        result = validate_sandbox_url("http://localhost:1234/command")
        assert result is not None
        assert "Scheme 'http' not allowed" in result


class TestBuildRequestArgs:
    @pytest.mark.parametrize(
        "connect_token,auth_token,expected_auth,expected_query_param",
        [
            ("modal-tok", "jwt-tok", "Bearer jwt-tok", "modal-tok"),
            ("modal-tok", None, "Bearer modal-tok", None),
            (None, "jwt-tok", "Bearer jwt-tok", None),
            (None, None, None, None),
        ],
        ids=[
            "jwt_with_modal_tunnel",
            "single_header_internal_caller",
            "jwt_only_no_modal",
            "no_tokens",
        ],
    )
    def test_auth_scheme(self, connect_token, auth_token, expected_auth, expected_query_param):
        headers, query_params = _build_request_args(connect_token, auth_token)
        assert headers.get("Authorization") == expected_auth
        assert query_params.get("_modal_connect_token") == expected_query_param
        assert headers["Content-Type"] == "application/json"


class TestSendAgentCommand:
    def _make_task_run(self, sandbox_url: str | None = None, connect_token: str | None = None):
        run = MagicMock()
        run.id = "test-run-id"
        run.state = {}
        if sandbox_url:
            run.state["sandbox_url"] = sandbox_url
        if connect_token:
            run.state["sandbox_connect_token"] = connect_token
        return run

    def test_no_sandbox_url(self):
        task_run = self._make_task_run()
        result = send_agent_command(task_run, "test_method")
        assert not result.success
        assert result.error == "No sandbox URL available"
        assert not result.retryable

    @patch("products.tasks.backend.logic.services.agent_command.validate_sandbox_url")
    def test_ssrf_blocked(self, mock_validate):
        mock_validate.return_value = "Address 127.0.0.1 is in blocked range"
        task_run = self._make_task_run(sandbox_url="https://evil.local/rpc")
        result = send_agent_command(task_run, "test_method")
        assert not result.success
        error = result.error or ""
        assert "validation failed" in error
        assert not result.retryable

    @patch("products.tasks.backend.logic.services.agent_command.validate_sandbox_url", return_value=None)
    @patch("products.tasks.backend.logic.services.agent_command.requests.post")
    @pytest.mark.parametrize("method", ["user_message", "credential_response"])
    def test_success(self, mock_post, mock_validate, method):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"jsonrpc": "2.0", "result": "ok"}
        mock_post.return_value = mock_resp

        task_run = self._make_task_run(sandbox_url="https://sandbox.modal.run/rpc", connect_token="tok")
        result = send_agent_command(task_run, method, params={"message": "hi"})

        assert result.success
        assert result.status_code == 200
        assert result.data == {"jsonrpc": "2.0", "result": "ok"}

        call_kwargs = mock_post.call_args
        assert call_kwargs.kwargs["headers"]["Authorization"] == "Bearer tok"
        assert call_kwargs.kwargs["json"]["method"] == method
        assert call_kwargs.args[0] == "https://sandbox.modal.run/rpc/command"

        if method == "credential_response":
            assert call_kwargs.kwargs["timeout"] == 5
            assert call_kwargs.kwargs["allow_redirects"] is False

    @patch("products.tasks.backend.logic.services.agent_command.validate_sandbox_url", return_value=None)
    @patch("products.tasks.backend.logic.services.agent_command.requests.post")
    def test_appends_command_path_when_missing_trailing_slash(self, mock_post, mock_validate):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"jsonrpc": "2.0", "result": "ok"}
        mock_post.return_value = mock_resp

        task_run = self._make_task_run(sandbox_url="http://localhost:6001", connect_token=None)
        result = send_agent_command(task_run, "user_message", params={"content": "hi"})

        assert result.success
        assert mock_post.call_args.args[0] == "http://localhost:6001/command"

    @patch("products.tasks.backend.logic.services.agent_command.validate_sandbox_url", return_value=None)
    @patch("products.tasks.backend.logic.services.agent_command.requests.post")
    def test_tunnel_auth_with_auth_token(self, mock_post, mock_validate):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"jsonrpc": "2.0", "result": "ok"}
        mock_post.return_value = mock_resp

        task_run = self._make_task_run(sandbox_url="https://sandbox.modal.run/rpc", connect_token="modal-tok")
        result = send_agent_command(task_run, "user_message", params={"message": "hi"}, auth_token="jwt-tok")

        assert result.success
        call_kwargs = mock_post.call_args
        assert call_kwargs.kwargs["headers"]["Authorization"] == "Bearer jwt-tok"
        assert call_kwargs.kwargs["params"] == {"_modal_connect_token": "modal-tok"}

    @patch("products.tasks.backend.logic.services.agent_command.validate_sandbox_url", return_value=None)
    @patch("products.tasks.backend.logic.services.agent_command.requests.post")
    def test_connection_error_is_retryable(self, mock_post, mock_validate):
        mock_post.side_effect = requests.ConnectionError("refused")
        task_run = self._make_task_run(sandbox_url="https://sandbox.modal.run/rpc")
        result = send_agent_command(task_run, "cancel")
        assert not result.success
        assert result.status_code == 502
        assert result.retryable

    @patch("products.tasks.backend.logic.services.agent_command.validate_sandbox_url", return_value=None)
    @patch("products.tasks.backend.logic.services.agent_command.requests.post")
    def test_timeout_is_retryable(self, mock_post, mock_validate):
        mock_post.side_effect = requests.Timeout("timed out")
        task_run = self._make_task_run(sandbox_url="https://sandbox.modal.run/rpc")
        result = send_agent_command(task_run, "cancel")
        assert not result.success
        assert result.status_code == 504
        assert result.retryable

    @pytest.mark.parametrize(
        "exception,expected_status,expected_turn_in_flight",
        [
            # turn_in_flight means "request delivered, sandbox still
            # processing" — callers (send_followup_to_sandbox) treat it as a
            # still-running turn, so a ConnectTimeout (never delivered) must
            # never set it.
            (requests.ReadTimeout("read timed out"), 504, True),
            (requests.ConnectTimeout("connect timed out"), 502, False),
        ],
        ids=["read_timeout_maps_to_504_in_flight", "connect_timeout_maps_to_502"],
    )
    @patch("products.tasks.backend.logic.services.agent_command.validate_sandbox_url", return_value=None)
    @patch("products.tasks.backend.logic.services.agent_command.requests.post")
    def test_timeout_kind_disambiguates_delivery(
        self, mock_post, mock_validate, exception, expected_status, expected_turn_in_flight
    ):
        mock_post.side_effect = exception
        task_run = self._make_task_run(sandbox_url="https://sandbox.modal.run/rpc")
        result = send_agent_command(task_run, "cancel")
        assert not result.success
        assert result.status_code == expected_status
        assert result.turn_in_flight is expected_turn_in_flight

    @patch("products.tasks.backend.logic.services.agent_command.validate_sandbox_url", return_value=None)
    @patch("products.tasks.backend.logic.services.agent_command.requests.post")
    def test_response_504_is_not_turn_in_flight(self, mock_post, mock_validate):
        # A 504 HTTP *response* (e.g. Modal tunnel gateway timeout) leaves
        # delivery unknown — it must never be conflated with the read-timeout
        # "delivered, still running" case.
        mock_resp = MagicMock()
        mock_resp.status_code = 504
        mock_post.return_value = mock_resp

        task_run = self._make_task_run(sandbox_url="https://sandbox.modal.run/rpc")
        result = send_agent_command(task_run, "cancel")
        assert not result.success
        assert result.status_code == 504
        assert result.turn_in_flight is False

    @patch("products.tasks.backend.logic.services.agent_command.validate_sandbox_url", return_value=None)
    @patch("products.tasks.backend.logic.services.agent_command.requests.post")
    def test_5xx_is_retryable(self, mock_post, mock_validate):
        mock_resp = MagicMock()
        mock_resp.status_code = 502
        mock_post.return_value = mock_resp

        task_run = self._make_task_run(sandbox_url="https://sandbox.modal.run/rpc")
        result = send_agent_command(task_run, "cancel")
        assert not result.success
        assert result.retryable

    @patch("products.tasks.backend.logic.services.agent_command.validate_sandbox_url", return_value=None)
    @patch("products.tasks.backend.logic.services.agent_command.requests.post")
    def test_4xx_is_not_retryable(self, mock_post, mock_validate):
        mock_resp = MagicMock()
        mock_resp.status_code = 401
        mock_post.return_value = mock_resp

        task_run = self._make_task_run(sandbox_url="https://sandbox.modal.run/rpc")
        result = send_agent_command(task_run, "cancel")
        assert not result.success
        assert not result.retryable

    @patch("products.tasks.backend.logic.services.agent_command.validate_sandbox_url", return_value=None)
    @patch("products.tasks.backend.logic.services.agent_command.requests.post")
    def test_no_active_session_400_is_retryable(self, mock_post, mock_validate):
        mock_resp = MagicMock()
        mock_resp.status_code = 400
        mock_resp.json.return_value = {"error": "No active session for this run"}
        mock_post.return_value = mock_resp

        task_run = self._make_task_run(sandbox_url="https://sandbox.modal.run/rpc")
        result = send_agent_command(task_run, "user_message", params={"content": "hi"})
        assert not result.success
        assert result.retryable
        assert result.error == "No active session for this run"

    @patch("products.tasks.backend.logic.services.agent_command.validate_sandbox_url", return_value=None)
    @patch("products.tasks.backend.logic.services.agent_command.requests.post")
    def test_jsonrpc_error_in_200_response_is_detected(self, mock_post, mock_validate):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": -32603, "message": "Output blocked by content filtering policy"},
        }
        mock_post.return_value = mock_resp

        task_run = self._make_task_run(sandbox_url="https://sandbox.modal.run/rpc")
        result = send_agent_command(task_run, "user_message", params={"content": "hi"})
        assert not result.success
        assert "content filtering" in (result.error or "")
        assert not result.retryable

    @patch("products.tasks.backend.logic.services.agent_command.validate_sandbox_url", return_value=None)
    @patch("products.tasks.backend.logic.services.agent_command.requests.post")
    @pytest.mark.parametrize(
        "message",
        [
            "Internal error: API Error: Content block not found",
            "Internal error: API Error: Content block is not a thinking block",
            "Cannot refresh session while a prompt turn is in flight",
            "Cannot refresh session while a query swap (refresh or /clear) is in progress",
            "Cannot refresh session before a thread is started",
        ],
    )
    def test_transient_rpc_error_is_retryable(self, mock_post, mock_validate, message):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": -32603, "message": message},
        }
        mock_post.return_value = mock_resp

        task_run = self._make_task_run(sandbox_url="https://sandbox.modal.run/rpc")
        result = send_agent_command(task_run, "user_message", params={"content": "hi"})

        assert not result.success
        assert result.retryable

    @patch("products.tasks.backend.logic.services.agent_command.validate_sandbox_url", return_value=None)
    @patch("products.tasks.backend.logic.services.agent_command.requests.post")
    @pytest.mark.parametrize("message", [None, {}, []])
    def test_malformed_jsonrpc_error_message_is_normalized(self, mock_post, mock_validate, message):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": -32603, "message": message},
        }
        mock_post.return_value = mock_resp

        task_run = self._make_task_run(sandbox_url="https://sandbox.modal.run/rpc")
        result = send_agent_command(task_run, "user_message", params={"content": "hi"})

        assert not result.success
        assert result.error == "Unknown agent error"
        assert not result.retryable


class TestSendUserMessage:
    @patch("products.tasks.backend.logic.services.agent_command.send_agent_command")
    @pytest.mark.parametrize(
        "message,artifacts,expected_params",
        [
            ("hello world", None, {"content": "hello world"}),
            (
                None,
                [{"id": "artifact-1", "name": "notes.txt"}],
                {"artifacts": [{"id": "artifact-1", "name": "notes.txt"}]},
            ),
            (
                "hello world",
                [{"id": "artifact-1", "name": "notes.txt"}],
                {"content": "hello world", "artifacts": [{"id": "artifact-1", "name": "notes.txt"}]},
            ),
        ],
        ids=["message_only", "artifacts_only", "message_and_artifacts"],
    )
    def test_sends_user_message_method(self, mock_send, message, artifacts, expected_params):
        mock_send.return_value = CommandResult(success=True, status_code=200)
        task_run = MagicMock()
        result = send_user_message(task_run, message, artifacts=artifacts)
        mock_send.assert_called_once_with(
            task_run,
            method="user_message",
            params=expected_params,
            auth_token=None,
            timeout=15,
        )
        assert result.success

    @patch("products.tasks.backend.logic.services.agent_command.send_agent_command")
    def test_sends_steer_flag(self, mock_send):
        mock_send.return_value = CommandResult(success=True, status_code=200)
        task_run = MagicMock()

        send_user_message(task_run, "change direction", steer=True)

        mock_send.assert_called_once_with(
            task_run,
            method="user_message",
            params={"content": "change direction", "steer": True},
            auth_token=None,
            timeout=15,
        )


class TestSendCancel:
    @patch("products.tasks.backend.logic.services.agent_command.send_agent_command")
    def test_sends_cancel_method(self, mock_send):
        mock_send.return_value = CommandResult(success=True, status_code=200)
        task_run = MagicMock()
        result = send_cancel(task_run)
        mock_send.assert_called_once_with(
            task_run,
            method="cancel",
            timeout=10,
            auth_token=None,
        )
        assert result.success


class TestSendRefreshSession:
    @pytest.mark.parametrize(
        "errno, temporary", [(socket.EAI_AGAIN, True), (socket.EAI_MEMORY, True), (socket.EAI_NONAME, False)]
    )
    @patch("products.tasks.backend.logic.services.agent_command.socket.getaddrinfo")
    def test_unresolved_host_names_a_temporary_resolver_failure(self, mock_getaddrinfo, errno, temporary):
        mock_getaddrinfo.side_effect = socket.gaierror(errno, "resolver error")
        task_run = MagicMock(id="test-run-id", state={"sandbox_url": "https://sandbox.modal.run"})

        result = send_refresh_session(task_run, [])

        assert not result.success
        assert (TEMPORARY_DNS_FAILURE_ERROR in (result.error or "")) is temporary

    @patch("products.tasks.backend.logic.services.agent_command.send_agent_command")
    def test_sends_refresh_session_method(self, mock_send):
        mock_send.return_value = CommandResult(success=True, status_code=200, data={"result": {"refreshed": True}})
        task_run = MagicMock()
        mcp_servers = [
            {
                "type": "http",
                "name": "posthog",
                "url": "https://mcp.posthog.com/mcp",
                "headers": [{"name": "Authorization", "value": "Bearer tok"}],
            }
        ]
        result = send_refresh_session(task_run, mcp_servers, auth_token="jwt")
        mock_send.assert_called_once_with(
            task_run,
            method=REFRESH_SESSION_METHOD,
            params={"mcpServers": mcp_servers},
            auth_token="jwt",
            timeout=REFRESH_TIMEOUT_SECONDS,
        )
        assert result.success
        assert REFRESH_SESSION_METHOD == "_posthog/refresh_session"


_HOGLAND_URL = "https://hogland.prod-us.posthog.dev"
_HOGLAND_SANDBOX_URL = f"{_HOGLAND_URL}/v1/hogboxes/hb-1/proxy/8080"


class TestSandboxTransportToken:
    @override_settings(HOGLAND_API_TOKEN="hog-tok", HOGLAND_API_URL=_HOGLAND_URL)
    def test_hogland_runs_use_the_backend_bearer_as_a_query_param(self):
        token, param = sandbox_transport_token(
            {"sandbox_backend": "hogland", "sandbox_connect_token": "stale"}, _HOGLAND_SANDBOX_URL
        )
        assert (token, param) == ("hog-tok", "token")

    @override_settings(HOGLAND_API_TOKEN="hog-tok", HOGLAND_API_URL=_HOGLAND_URL)
    def test_hogland_bearer_is_withheld_when_the_url_is_not_the_hogland_host(self):
        # A forged sandbox_backend must not send the account bearer to an
        # arbitrary host — the URL host, not the state flag, authorizes it.
        token, param = sandbox_transport_token(
            {"sandbox_backend": "hogland", "sandbox_connect_token": "modal-tok"},
            "https://attacker.example/steal",
        )
        assert (token, param) == ("modal-tok", "_modal_connect_token")

    @override_settings(HOGLAND_API_TOKEN="hog-tok", HOGLAND_API_URL=_HOGLAND_URL)
    @pytest.mark.parametrize(
        "sandbox_url",
        [
            "https://hogland.prod-us.posthog.dev:9999/v1/hogboxes/hb-1/proxy/8080",  # wrong port
            "http://hogland.prod-us.posthog.dev/v1/hogboxes/hb-1/proxy/8080",  # wrong scheme
            "hogland.prod-us.posthog.dev/v1/hogboxes/hb-1/proxy/8080",  # scheme-less -> hostname None
        ],
        ids=["wrong_port", "wrong_scheme", "scheme_less"],
    )
    def test_hogland_bearer_is_withheld_on_origin_mismatch(self, sandbox_url):
        token, param = sandbox_transport_token(
            {"sandbox_backend": "hogland", "sandbox_connect_token": "m"}, sandbox_url
        )
        assert (token, param) == ("m", "_modal_connect_token")

    @override_settings(DEBUG=True)
    @pytest.mark.parametrize(
        "hogland_api_url,sandbox_url,expects_bearer",
        [
            # Local dev (SANDBOX_PROVIDER=hogland, DEBUG) reaches a loopback host over
            # http and must keep the bearer.
            ("http://localhost:8010", "http://localhost:8010/v1/hogboxes/hb-1/proxy/8080", True),
            ("http://127.0.0.1:8010", "http://127.0.0.1:8010/v1/hogboxes/hb-1/proxy/8080", True),
            # A non-loopback http origin must never receive the bearer, even in DEBUG.
            ("http://evil.example.com", "http://evil.example.com/v1/hogboxes/hb-1/proxy/8080", False),
        ],
        ids=["loopback_localhost", "loopback_127", "remote_http"],
    )
    def test_loopback_http_keeps_the_bearer_only_in_debug(self, hogland_api_url, sandbox_url, expects_bearer):
        with override_settings(HOGLAND_API_TOKEN="hog-tok", HOGLAND_API_URL=hogland_api_url):
            token, param = sandbox_transport_token(
                {"sandbox_backend": "hogland", "sandbox_connect_token": "m"}, sandbox_url
            )
        if expects_bearer:
            assert (token, param) == ("hog-tok", "token")
        else:
            assert (token, param) == ("m", "_modal_connect_token")

    @override_settings(DEBUG=False)
    @pytest.mark.parametrize(
        "hogland_api_url,sandbox_url",
        [
            ("http://localhost:8010", "http://localhost:8010/v1/hogboxes/hb-1/proxy/8080"),
            ("http://127.0.0.1:8010", "http://127.0.0.1:8010/v1/hogboxes/hb-1/proxy/8080"),
        ],
        ids=["loopback_localhost", "loopback_127"],
    )
    def test_loopback_http_withholds_the_bearer_outside_debug(self, hogland_api_url, sandbox_url):
        # pytest.ini forces DEBUG=1, so the DEBUG=True case above cannot prove the gate.
        # Flip DEBUG off and the loopback-http exception must close: even a loopback origin
        # falls back to the modal token rather than the account-wide bearer.
        with override_settings(HOGLAND_API_TOKEN="hog-tok", HOGLAND_API_URL=hogland_api_url):
            token, param = sandbox_transport_token(
                {"sandbox_backend": "hogland", "sandbox_connect_token": "m"}, sandbox_url
            )
        assert (token, param) == ("m", "_modal_connect_token")

    def test_hogland_runs_read_the_rotating_token_file_fresh_per_request(self, tmp_path):
        token_path = tmp_path / "token"
        token_path.write_text("rotated-1\n")
        state = {"sandbox_backend": "hogland"}
        with override_settings(
            HOGLAND_API_TOKEN="static-tok", HOGLAND_API_TOKEN_FILE=str(token_path), HOGLAND_API_URL=_HOGLAND_URL
        ):
            first = sandbox_transport_token(state, _HOGLAND_SANDBOX_URL)
            token_path.write_text("rotated-2\n")
            second = sandbox_transport_token(state, _HOGLAND_SANDBOX_URL)
        assert first == ("rotated-1", "token")
        assert second == ("rotated-2", "token")

    @pytest.mark.parametrize(
        "state",
        [
            None,
            {},
            {"sandbox_connect_token": "modal-tok"},
            {"sandbox_backend": "modal", "sandbox_connect_token": "modal-tok"},
        ],
        ids=["no_state", "empty_state", "implicit_modal", "explicit_modal"],
    )
    def test_modal_runs_keep_the_persisted_connect_token(self, state):
        token, param = sandbox_transport_token(state)
        assert param == "_modal_connect_token"
        assert token == (state or {}).get("sandbox_connect_token")


class TestBuildRequestArgsHoglandParam:
    def test_jwt_plus_hogland_token_travels_in_the_token_query_param(self):
        headers, query_params = _build_request_args("hog-tok", "jwt-tok", token_param="token")
        assert headers["Authorization"] == "Bearer jwt-tok"
        assert query_params == {"token": "hog-tok"}

    def test_hogland_token_never_lands_in_the_authorization_header_without_a_jwt(self):
        # The hogland proxy strips an Authorization header it consumed, so a
        # header-borne token would leave the agent-server no auth context at all.
        headers, query_params = _build_request_args("hog-tok", None, token_param="token")
        assert "Authorization" not in headers
        assert query_params == {"token": "hog-tok"}


class TestUserFacingAgentError:
    @pytest.mark.parametrize(
        "error,expected",
        [
            ("Internal error: API Error: Content block not found", CONTENT_BLOCK_USER_ERROR),
            ("Internal error: API Error: Content block is not a thinking block", CONTENT_BLOCK_USER_ERROR),
            ("Internal error: API Error: 402 admission rejected", "Internal error: API Error: 402 admission rejected"),
            (None, "Failed to send message to sandbox"),
        ],
    )
    def test_content_block_rejections_are_rewritten(self, error, expected):
        assert user_facing_agent_error(error) == expected
