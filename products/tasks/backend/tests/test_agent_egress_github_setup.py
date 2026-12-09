import io
import sys
import json
import signal
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from products.tasks.backend.logic.services.agent_egress_github_setup import github_read_helper
from products.tasks.backend.logic.services.modal_egress_probe import GITHUB_READ_HELPER_PATH, ModalEgressProbe


class TestAgentEgressGitHubSetup(SimpleTestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.capability = self.directory / "capability"
        self.source = github_read_helper(
            relay_name="egress-relay-" + "1" * 32,
            capability_path=str(self.capability),
            repositories={"example/repo": ("pull_request_get", "pull_request_list")},
        )
        self.response = json.dumps({"items": [{"number": 2}], "next_page": None, "incomplete": False}).encode()

    def run_helper(self, args: list[str], connection: type) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.object(sys, "argv", ["github-read.py", *args]),
            patch("http.client.HTTPConnection", connection),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            try:
                exec(compile(self.source, "github-read.py", "exec"), {"__name__": "__main__"})
            except SystemExit as error:
                status = error.code if isinstance(error.code, int) else 1
            else:
                status = 0
        return status, stdout.getvalue(), stderr.getvalue()

    def test_reads_fresh_capability_and_uses_only_fixed_relay_route(self) -> None:
        parent = self

        class Response:
            status = 200
            body: bytes

            def read1(self, size: int) -> bytes:
                result, self.body = self.body[:size], self.body[size:]
                return result

            def __init__(self) -> None:
                self.body = parent.response

        class Connection:
            def __init__(self, host: str, port: int, timeout: int) -> None:
                self.host, self.port, self.timeout = host, port, timeout
                self.sock = self
                self.request_args: tuple[str, str, bytes, dict[str, str]] | None = None
                calls.append(self)

            def connect(self) -> None:
                pass

            def settimeout(self, timeout: float) -> None:
                pass

            def request(self, method: str, path: str, *, body: bytes, headers: dict[str, str]) -> None:
                self.request_args = method, path, body, headers

            def getresponse(self) -> Response:
                return Response()

            def close(self) -> None:
                pass

        calls: list[Connection] = []
        for capability in ("first-capability", "renewed-capability"):
            self.capability.write_text(capability)
            status, stdout, stderr = self.run_helper(["pull_request_list", "example/repo"], Connection)
            self.assertEqual((status, stderr), (0, ""))
            self.assertEqual(json.loads(stdout), {"items": [{"number": 2}], "next_page": None, "incomplete": False})
        self.assertEqual(len(calls), 2)
        for call, token in zip(calls, ("first-capability", "renewed-capability"), strict=True):
            self.assertEqual((call.host, call.port), ("egress-relay-" + "1" * 32, 8080))
            request_args = call.request_args
            assert request_args is not None
            method, path, body, headers = request_args
            self.assertEqual((method, path), ("POST", "/v1/github/read"))
            self.assertEqual(
                json.loads(body),
                {
                    "operation": "pull_request_list",
                    "repository": "example/repo",
                    "state": "all",
                    "page": 1,
                    "per_page": 30,
                },
            )
            self.assertEqual(
                headers,
                {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "application/json"},
            )

    def test_invalid_inputs_capability_redirect_and_oversized_response_fail_closed(self) -> None:
        class Connection:
            status = 200
            retry_after: str | None = None
            response_body = b'{"items":[],"next_page":null,"incomplete":false}'
            instances = 0

            def __init__(self, *args: object, **kwargs: object) -> None:
                type(self).instances += 1
                self.sock = self
                self.body = type(self).response_body

            def connect(self) -> None:
                pass

            def settimeout(self, timeout: float) -> None:
                pass

            def request(self, *args: object, **kwargs: object) -> None:
                pass

            def getresponse(self):
                return self

            def getheader(self, name: str) -> str | None:
                return type(self).retry_after if name == "Retry-After" else None

            def read1(self, size: int) -> bytes:
                result, self.body = self.body[:size], self.body[size:]
                return result

            def close(self) -> None:
                pass

        self.capability.write_bytes(b"valid-capability")
        status, stdout, stderr = self.run_helper(["pull_request_get", "example/repo", "2147483648"], Connection)
        self.assertEqual(status, 1)
        self.assertEqual((stdout, stderr), ("", '{"error":"invalid_request"}\n'))
        self.assertEqual(Connection.instances, 0)
        self.capability.write_bytes(b"c" * 8193)
        status, stdout, stderr = self.run_helper(["pull_request_list", "example/repo"], Connection)
        self.assertEqual(status, 1)
        self.assertEqual((stdout, stderr), ("", '{"error":"unavailable"}\n'))
        self.assertEqual(Connection.instances, 0)
        self.capability.write_bytes(b"valid-capability")
        Connection.status = 429
        Connection.retry_after = "60"
        status, stdout, stderr = self.run_helper(["pull_request_list", "example/repo"], Connection)
        self.assertEqual((status, stdout, stderr), (1, "", '{"error":"rate_limited","retry_after":60}\n'))
        Connection.retry_after = "3601"
        status, stdout, stderr = self.run_helper(["pull_request_list", "example/repo"], Connection)
        self.assertEqual((status, stdout, stderr), (1, "", '{"error":"unavailable"}\n'))
        Connection.status = 302
        Connection.retry_after = None
        status, stdout, stderr = self.run_helper(["pull_request_list", "example/repo"], Connection)
        self.assertEqual((status, stdout, stderr), (1, "", '{"error":"unavailable"}\n'))
        Connection.status = 200
        unicode_title = "é" * 400000
        Connection.response_body = json.dumps(
            {"items": [{"title": unicode_title}], "next_page": None, "incomplete": False}, ensure_ascii=False
        ).encode("utf-8")
        status, stdout, stderr = self.run_helper(["pull_request_list", "example/repo"], Connection)
        self.assertEqual((status, stderr), (0, ""))
        output = json.loads(stdout)
        self.assertEqual(output["items"][0]["title"], unicode_title)
        self.assertLessEqual(len(stdout.encode("utf-8")), 2 * 1024 * 1024)
        Connection.response_body = b" " * (2 * 1024 * 1024 + 1)
        status, stdout, stderr = self.run_helper(["pull_request_list", "example/repo"], Connection)
        self.assertEqual((status, stdout, stderr), (1, "", '{"error":"unavailable"}\n'))

        class TimedOutConnection(Connection):
            def getresponse(self):
                signal.raise_signal(signal.SIGALRM)

        status, stdout, stderr = self.run_helper(["pull_request_list", "example/repo"], TimedOutConnection)
        self.assertEqual((status, stdout, stderr), (1, "", '{"error":"unavailable"}\n'))

    def test_helper_configuration_rejects_bad_scope_and_relay(self) -> None:
        with self.assertRaises(ValueError):
            github_read_helper(
                relay_name="egress-relay-" + "1" * 32,
                capability_path=str(self.capability),
                repositories={"example/repo": ("pull_request_files",)},
            )
        with self.assertRaises(ValueError):
            github_read_helper(
                relay_name="github.com",
                capability_path=str(self.capability),
                repositories={"example/repo": ("pull_request_get",)},
            )

    def test_probe_installs_only_the_helper_source(self) -> None:
        class FileSystem:
            def __init__(self) -> None:
                self.writes: list[tuple[str, str]] = []

            def write_text(self, source: str, path: str) -> None:
                self.writes.append((source, path))

        class Guest:
            def __init__(self) -> None:
                self.filesystem = FileSystem()

        guest = Guest()
        probe = ModalEgressProbe(MagicMock(), MagicMock(), "https://run.example.com", 600, "egress-relay-" + "1" * 32)
        cast(Any, probe.sandbox)._sandbox = guest
        commands: list[tuple[str, ...]] = []

        def record_execute(_guest: object, *args: str) -> None:
            commands.append(args)

        with patch.object(ModalEgressProbe, "_execute", side_effect=record_execute):
            probe.configure_github_api_reads({"example/repo": ("pull_request_get",)})
        source, path = guest.filesystem.writes[0]
        self.assertEqual(len(guest.filesystem.writes), 1)
        self.assertEqual(path, GITHUB_READ_HELPER_PATH)
        self.assertIn('"pull_request_get"', source)
        self.assertNotIn("GITHUB_TOKEN", source)
        self.assertEqual(commands, [("chmod", "600", GITHUB_READ_HELPER_PATH)])
