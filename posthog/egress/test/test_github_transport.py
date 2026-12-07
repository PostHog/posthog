import os
import asyncio
from threading import Event
from uuid import uuid4

from unittest.mock import AsyncMock, MagicMock, patch

from django.test import SimpleTestCase, override_settings

import aiohttp
import requests
from aioresponses import aioresponses
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from parameterized import parameterized
from prometheus_client import REGISTRY
from requests.structures import CaseInsensitiveDict

from posthog.egress.github.limiter import GitHubRateResource
from posthog.egress.github.observability import github_egress
from posthog.egress.github.transport import (
    AsyncGitHubClient,
    GitHubClient,
    GitHubEgressBudgetExhausted,
    async_github_request,
    github_api_path,
    github_raw_request,
    github_request,
)
from posthog.egress.limiter.policies import Priority
from posthog.egress.transport.async_client import EnvironmentProxyRequest


def _response(status: int = 200) -> requests.Response:
    response = requests.models.Response()
    response.status_code = status
    response.headers = CaseInsensitiveDict({})
    prepared = requests.models.PreparedRequest()
    prepared.method = "GET"
    prepared.url = "https://api.github.com/search/code"
    response.request = prepared
    return response


class TestGitHubTransport(SimpleTestCase):
    @parameterized.expand([(False,), (True,)])
    async def test_cancelled_http_read_is_counted_without_masking_cancellation(self, broken_metrics: bool) -> None:
        entered = asyncio.Event()
        closed = asyncio.Event()
        installation_id = str(uuid4().int)

        async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
                entered.set()
                self.assertEqual(await asyncio.wait_for(reader.read(), 3), b"")
                closed.set()
            finally:
                writer.close()
                await writer.wait_closed()

        recorder = github_egress.record_exception
        with (
            patch.dict(os.environ, {"no_proxy": "127.0.0.1"}),
            patch.object(github_egress, "record_exception", side_effect=RuntimeError if broken_metrics else recorder),
        ):
            async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
                with patch(
                    "posthog.egress.github.transport._API_URL",
                    f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}",
                ):
                    async with aiohttp.ClientSession(
                        request_class=EnvironmentProxyRequest, trust_env=False, timeout=aiohttp.ClientTimeout(total=3)
                    ) as session:
                        task = asyncio.create_task(
                            async_github_request(
                                session,
                                "GET",
                                "/repos/example/repo/pulls/7",
                                source="test",
                                installation_id=installation_id,
                                priority=Priority.BATCH,
                            )
                        )
                        try:
                            await asyncio.wait_for(entered.wait(), 3)
                        finally:
                            task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                        await asyncio.wait_for(closed.wait(), 3)
        self.assertEqual(
            REGISTRY.get_sample_value(
                "github_integration_api_requests_total",
                {
                    "installation_id": installation_id,
                    "method": "GET",
                    "endpoint": "/repos/{owner}/{repo}/pulls/{id}",
                    "status_code": "cancelled",
                    "source": "test",
                },
            ),
            None if broken_metrics else 1,
        )

    async def test_cancelled_admission_is_not_counted_as_an_http_request(self) -> None:
        installation_id = str(uuid4().int)
        session = AsyncMock()
        session.request.side_effect = AssertionError("A cancelled admission dispatched HTTP")
        with patch.object(AsyncGitHubClient, "_consume", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await async_github_request(
                    session,
                    "GET",
                    "/",
                    source="test",
                    installation_id=installation_id,
                    priority=Priority.BATCH,
                )
        self.assertIsNone(
            REGISTRY.get_sample_value(
                "github_integration_api_requests_total",
                {
                    "installation_id": installation_id,
                    "method": "GET",
                    "endpoint": "/",
                    "status_code": "cancelled",
                    "source": "test",
                },
            )
        )

    async def test_async_policy_cache_reads_do_not_block_the_event_loop(self) -> None:
        entered = Event()
        released = Event()
        released_while_waiting: list[bool] = []

        def read_cache(*args: object, **kwargs: object) -> None:
            entered.set()
            released_while_waiting.append(released.wait(timeout=3))

        url = "https://api.github.com/repos/example/repo/pulls/7"
        with (
            patch("django.core.cache.backends.locmem.LocMemCache.get", side_effect=read_cache),
            aioresponses() as upstream,
        ):
            upstream.get(url, payload={"number": 7})
            async with aiohttp.ClientSession() as session:
                task = asyncio.create_task(
                    async_github_request(
                        session,
                        "GET",
                        "/repos/example/repo/pulls/7",
                        source="test",
                        installation_id=str(uuid4().int),
                        priority=Priority.BATCH,
                    )
                )
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                finally:
                    released.set()
                async with await task as response:
                    self.assertEqual(await response.json(), {"number": 7})
        self.assertTrue(released_while_waiting)
        self.assertTrue(all(released_while_waiting))

    @override_settings(GITHUB_EGRESS_PER_MINUTE_BUDGET=1)
    async def test_async_transport_shares_the_gate_headers_and_metrics(self) -> None:
        installation_id = str(uuid4().int)
        url = "https://api.github.com/repos/example/repo/pulls/7"
        headers = {"X-RateLimit-Remaining": "4999", "X-RateLimit-Resource": "core"}
        with aioresponses() as upstream:
            async with aiohttp.ClientSession() as session:
                upstream.get(url, payload={"number": 7}, headers=headers)
                response = await async_github_request(
                    session,
                    "GET",
                    "/repos/example/repo/pulls/7",
                    headers={"Authorization": "Bearer synthetic-token"},
                    source="test",
                    installation_id=installation_id,
                    priority=Priority.BATCH,
                )
                async with response:
                    self.assertEqual(await response.json(), {"number": 7})
                with self.assertRaises(GitHubEgressBudgetExhausted):
                    await async_github_request(
                        session,
                        "GET",
                        "/repos/example/repo/pulls/7",
                        source="test",
                        installation_id=installation_id,
                        priority=Priority.BATCH,
                    )
                sent = next(iter(upstream.requests.values()))
                self.assertEqual(len(sent), 1)
                self.assertEqual(
                    sent[0].kwargs["headers"],
                    {
                        "Authorization": "Bearer synthetic-token",
                        "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28",
                    },
                )
        self.assertEqual(
            REGISTRY.get_sample_value(
                "github_integration_api_requests_total",
                {
                    "installation_id": installation_id,
                    "method": "GET",
                    "endpoint": "/repos/{owner}/{repo}/pulls/{id}",
                    "status_code": "200",
                    "source": "test",
                },
            ),
            1,
        )
        self.assertEqual(
            REGISTRY.get_sample_value(
                "github_integration_api_rate_limit_remaining", {"installation_id": installation_id, "resource": "core"}
            ),
            4999,
        )

    @parameterized.expand(
        [
            ("success", 200, True, "UNSET"),
            ("http_error", 429, True, "ERROR"),
            ("denied_critical_call_proceeds", 200, False, "UNSET"),
        ]
    )
    def test_request_records_normalized_client_span(
        self, _name: str, status_code: int, granted: bool, span_status: str
    ) -> None:
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))

        with (
            patch("posthog.egress.transport.transport.tracer", provider.get_tracer("test")),
            patch("posthog.egress.github.transport.consume_github_installation_sync", return_value=granted),
            patch("requests.request", return_value=_response(status_code)),
        ):
            github_request(
                "GET",
                "/repos/example/repo/branches?page=1",
                source="integration",
                installation_id="42",
                endpoint="/repos/{owner}/{repo}/branches",
                priority=Priority.CRITICAL,
            )

        span = exporter.get_finished_spans()[0]
        assert span.name == "github.http.request"
        assert span.kind.name == "CLIENT"
        assert span.attributes == {
            "http.request.method": "GET",
            "server.address": "api.github.com",
            "egress.domain": "github",
            "egress.source": "integration",
            "egress.priority": "critical",
            "egress.endpoint": "/repos/{owner}/{repo}/branches",
            "egress.scoped": True,
            "egress.admission.granted": granted,
            "github.resource": "core",
            "http.response.status_code": status_code,
        }
        assert span.status.status_code.name == span_status

    @parameterized.expand(
        [
            ("code_search", "/search/code?q=x", GitHubRateResource.CODE_SEARCH),
            ("core", "/repos/o/r/pulls/1", GitHubRateResource.CORE),
        ]
    )
    def test_consume_routes_resource_by_url(self, _name: str, url: str, expected: GitHubRateResource) -> None:
        # The gate must charge each URL to the meter GitHub bills it against — the whole point of the
        # per-resource split. A regression here reverts /search/code to the core envelope.
        client = GitHubClient()
        with patch("posthog.egress.github.transport.consume_github_installation_sync", return_value=True) as consume:
            client._consume("42", MagicMock(), "test", url)
        assert consume.call_args.kwargs["resource"] == expected

    def test_identity_blind_call_never_touches_the_limiter(self) -> None:
        # A None installation_id (public token / raw PAT) records volume only and must skip the gate,
        # or unrelated tokens would share and clobber one phantom budget.
        with (
            patch("posthog.egress.github.transport.consume_github_installation_sync") as consume,
            patch("requests.request", return_value=_response()),
            patch.object(github_egress, "record_requests_response") as record,
        ):
            github_request(
                "GET",
                "/search/code?q=x",
                source="test",
                installation_id=None,
                priority=Priority.CRITICAL,
            )
        consume.assert_not_called()
        assert record.call_args.kwargs["scope"] is None

    def test_span_marks_a_gate_error(self) -> None:
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))

        with (
            patch("posthog.egress.transport.transport.tracer", provider.get_tracer("test")),
            patch("posthog.egress.github.transport.consume_github_installation_sync", side_effect=RuntimeError),
            patch("requests.request") as send,
            self.assertRaises(RuntimeError),
        ):
            github_request(
                "GET",
                "/repos/example/repo",
                source="test",
                installation_id="42",
                priority=Priority.CRITICAL,
            )

        send.assert_not_called()
        span = exporter.get_finished_spans()[0]
        assert span.attributes is not None
        assert span.attributes["error.type"] == "RuntimeError"
        assert span.status.status_code.name == "ERROR"

    def test_span_uses_the_request_host_for_raw_github_urls(self) -> None:
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))

        with (
            patch("posthog.egress.transport.transport.tracer", provider.get_tracer("test")),
            patch("requests.request", return_value=_response()),
        ):
            github_raw_request(
                "GET",
                "/PostHog/posthog/main/README.md",
                source="test",
                priority=Priority.CRITICAL,
            )

        attributes = exporter.get_finished_spans()[0].attributes
        assert attributes is not None
        assert attributes["server.address"] == "raw.githubusercontent.com"

    def test_span_uses_the_final_response_host_after_redirects(self) -> None:
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        response = _response()
        response.url = "https://uploads.github.com/repos/example/repo/archive.zip"

        with (
            patch("posthog.egress.transport.transport.tracer", provider.get_tracer("test")),
            patch("requests.request", return_value=response),
        ):
            github_request("GET", "/repos/example/repo/archive", source="test", priority=Priority.CRITICAL)

        attributes = exporter.get_finished_spans()[0].attributes
        assert attributes is not None
        assert attributes["server.address"] == "uploads.github.com"

    def test_span_handles_response_without_url(self) -> None:
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        response = MagicMock(spec=["status_code", "headers"])
        response.status_code = 200
        response.headers = CaseInsensitiveDict()

        with (
            patch("posthog.egress.transport.transport.tracer", provider.get_tracer("test")),
            patch("requests.request", return_value=response),
        ):
            assert github_request("GET", "/repos/example/repo", source="test", priority=Priority.CRITICAL) is response

        attributes = exporter.get_finished_spans()[0].attributes
        assert attributes is not None
        assert attributes["server.address"] == "api.github.com"

    def test_span_matches_identity_blind_request_without_explicit_endpoint(self) -> None:
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))

        with (
            patch("posthog.egress.transport.transport.tracer", provider.get_tracer("test")),
            patch("requests.request", return_value=_response()),
        ):
            github_request(
                "GET",
                "/repos/example/repo/branches?page=1",
                source="test",
                installation_id="",
                priority=Priority.CRITICAL,
            )

        attributes = exporter.get_finished_spans()[0].attributes
        assert attributes is not None
        assert attributes["egress.endpoint"] == "/repos/{owner}/{repo}/branches"
        assert attributes["egress.scoped"] is False
        assert "egress.admission.granted" not in attributes

    @parameterized.expand(
        [
            ("no_leading_slash", "repos/example/repo"),
            ("absolute_url", "https://api.github.com/repos/example/repo?access_token=ghp_example"),
            ("protocol_relative", "//evil.example.com/repos/example/repo"),
            ("dot_segment", "/repos/../user"),
        ]
    )
    def test_request_refuses_a_path_that_is_not_an_api_path(self, _name: str, path: str) -> None:
        with patch("requests.request") as send, self.assertRaises(ValueError) as raised:
            github_request("GET", path, source="test", priority=Priority.CRITICAL)
        send.assert_not_called()
        assert path not in str(raised.exception)

    @parameterized.expand(
        [
            ("path_only", "https://api.github.com/repos/o/r/pulls", "/repos/o/r/pulls"),
            (
                "keeps_query",
                "https://api.github.com/repos/o/r/pulls?page=2&per_page=100",
                "/repos/o/r/pulls?page=2&per_page=100",
            ),
            ("foreign_host", "https://evil.example.com/repos/o/r/pulls", None),
            ("lookalike_host", "https://api.github.com.evil.example.com/repos/o/r", None),
            ("userinfo", "https://user@api.github.com/repos/o/r", None),
            ("port", "https://api.github.com:8443/repos/o/r", None),
            ("token_in_query_on_foreign_host", "https://evil.example.com/x?access_token=ghp_example", None),
            ("plain_http", "http://api.github.com/repos/o/r", None),
            ("no_path", "https://api.github.com", None),
        ]
    )
    def test_github_api_path_accepts_only_the_api_host(self, _name: str, url: str, expected: str | None) -> None:
        if expected is None:
            with self.assertRaises(ValueError) as raised:
                github_api_path(url)
            assert url not in str(raised.exception)
            return
        assert github_api_path(url) == expected
