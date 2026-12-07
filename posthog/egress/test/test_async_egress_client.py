import gc
import os
import ssl
import gzip
import socket
import asyncio
import weakref
import subprocess
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from queue import Queue
from threading import Event

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from django.test import override_settings

import aiohttp
from aiohttp.abc import ResolveResult
from aiohttp.client_proto import ResponseHandler
from aiohttp.http_parser import RawResponseMessage
from asgiref.sync import async_to_sync
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from yarl import URL

from posthog.egress.github.transport import async_github_request
from posthog.egress.limiter.policies import Priority
from posthog.egress.observability.observability import EgressObservability
from posthog.egress.transport.async_client import (
    MAX_PENDING_DNS_LOOKUPS,
    MAX_PENDING_QUOTA_WRITES,
    MAX_SYNC_EGRESS_CALLS,
    EnvironmentProxyRequest,
    NoDecompressionConnector,
    SharedDNSResolver,
    environment_ssl_context,
    run_sync_egress,
    sync_egress_team,
)
from posthog.egress.transport.transport import AsyncEgressClient, EgressBudgetExhausted


@pytest.mark.parametrize("fail", [False, True])
@pytest.mark.parametrize("optional_write", [False, True])
@pytest.mark.parametrize("single_worker", [False, True])
async def test_sync_egress_capacity_survives_cancellation_until_work_finishes(
    fail: bool, optional_write: bool, single_worker: bool
) -> None:
    loop = asyncio.get_running_loop()
    started = asyncio.Queue[int]()
    release = Event()
    executed: list[int] = []

    def blocked(index: int) -> bool:
        executed.append(index)
        loop.call_soon_threadsafe(started.put_nowait, index)
        if not release.wait(5):
            raise TimeoutError("Cache test was not released")
        if fail:
            raise OSError("Synthetic cache failure")
        return True

    limit = MAX_PENDING_QUOTA_WRITES if optional_write else MAX_SYNC_EGRESS_CALLS
    executor_name = "_quota_executor" if optional_write else "_sync_executor"
    workers = 1 if single_worker else limit
    with (
        patch.object(loop, "call_exception_handler") as unhandled,
        ThreadPoolExecutor(max_workers=workers) as executor,
    ):
        with patch(f"posthog.egress.transport.async_client.{executor_name}", executor):
            pending = [
                asyncio.create_task(
                    run_sync_egress(partial(blocked, index), write_key=str(index) if optional_write else None)
                )
                for index in range(limit)
            ]
            try:
                for _ in range(workers):
                    await asyncio.wait_for(started.get(), timeout=1)
                for task in pending:
                    task.cancel()
                outcomes = await asyncio.gather(*pending, return_exceptions=True)
                assert all(
                    value is True if optional_write else isinstance(value, asyncio.CancelledError) for value in outcomes
                )
                for _ in range(32):
                    if optional_write:
                        assert await run_sync_egress(partial(blocked, 99), write_key="99") is False
                        assert await run_sync_egress(lambda: True) is True
                    else:
                        with pytest.raises(aiohttp.ClientError, match="capacity unavailable"):
                            await run_sync_egress(partial(blocked, 99))
                assert len(executed) == workers
            finally:
                release.set()
                await asyncio.gather(*pending, return_exceptions=True)
                executor.shutdown(wait=True)
        pending.clear()
        outcomes.clear()
        del task
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        gc.collect()
        unhandled.assert_not_called()
    assert sorted(executed) == list(range(limit))
    assert await run_sync_egress(lambda: True, write_key="finished" if optional_write else None) is True


@pytest.mark.parametrize("fail", [False, True])
async def test_cancelled_team_cannot_fill_admission_pool(fail: bool) -> None:
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = Event()
    executed: list[int] = []

    def blocked() -> bool:
        executed.append(1)
        loop.call_soon_threadsafe(started.set)
        if not release.wait(5):
            raise TimeoutError("Admission test was not released")
        if fail:
            raise OSError("Synthetic cache failure")
        return True

    async def request(team_id: int, function: Callable[[], bool]) -> bool | None:
        with sync_egress_team(team_id):
            return await run_sync_egress(function)

    with ThreadPoolExecutor(max_workers=MAX_SYNC_EGRESS_CALLS) as executor:
        with patch("posthog.egress.transport.async_client._sync_executor", executor):
            task = asyncio.create_task(request(1, blocked))
            try:
                await asyncio.wait_for(started.wait(), timeout=1)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                for _ in range(32):
                    with pytest.raises(aiohttp.ClientError, match="team admission capacity unavailable"):
                        await request(1, blocked)
                    assert await request(2, lambda: True) is True
                assert executed == [1]
            finally:
                release.set()
                await asyncio.gather(task, return_exceptions=True)
    assert await request(1, lambda: True) is True


async def test_timed_out_github_admission_cannot_dispatch_after_cache_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = Event()
    received: list[bytes] = []

    def consume(*args, **kwargs) -> bool:
        loop.call_soon_threadsafe(started.set)
        if not release.wait(5):
            raise TimeoutError("Cache test was not released")
        return True

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            received.append(await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=3))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n[]")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with (
        await asyncio.start_server(serve, "127.0.0.1", 0) as server,
        aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3)) as session,
    ):
        monkeypatch.setattr(
            "posthog.egress.github.transport._API_URL", f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        )
        with (
            ThreadPoolExecutor(max_workers=MAX_SYNC_EGRESS_CALLS) as executor,
            patch("posthog.egress.transport.async_client._sync_executor", executor),
            patch("posthog.egress.github.transport._github_client._consume", side_effect=consume),
        ):

            async def request() -> None:
                async with asyncio.timeout(0.1):
                    await async_github_request(
                        session, "GET", "/pulls", source="test", installation_id="1", priority=Priority.BATCH
                    )

            task = asyncio.create_task(request())
            try:
                await asyncio.wait_for(started.wait(), timeout=1)
                done, _ = await asyncio.wait({task}, timeout=1)
                assert task in done
                with pytest.raises(TimeoutError):
                    await task
                assert not received
            finally:
                release.set()
                await asyncio.gather(task, return_exceptions=True)
        with patch("posthog.egress.github.transport._github_client._consume", return_value=True):
            async with await async_github_request(
                session, "GET", "/pulls", source="test", installation_id="1", priority=Priority.BATCH
            ) as response:
                assert await response.read() == b"[]"
        assert len(received) == 1


@pytest.mark.parametrize("status", [407, 502])
async def test_connect_error_payload_stays_compressed(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    body = gzip.compress(b"x" * 65536)
    payload_sizes: list[int] = []
    requests: list[bytes] = []

    async def proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            requests.append(await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3))
            headers = (
                f"HTTP/1.1 {status} Proxy failure\r\nContent-Encoding: gzip\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
            ).encode()
            writer.write(headers + body)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    connector = NoDecompressionConnector()
    factory = connector._factory

    def observed_protocol() -> ResponseHandler:
        protocol = factory()
        feed_data = protocol.feed_data

        def observe(data: tuple[RawResponseMessage, aiohttp.StreamReader], size: int = 0) -> None:
            payload_sizes.append(data[1].total_bytes)
            feed_data(data, size)

        monkeypatch.setattr(protocol, "feed_data", observe)
        return protocol

    monkeypatch.setattr(connector, "_factory", observed_protocol)
    async with (
        await asyncio.start_server(proxy, "127.0.0.1", 0) as server,
        aiohttp.ClientSession(
            connector=connector, auto_decompress=False, timeout=aiohttp.ClientTimeout(total=3)
        ) as session,
    ):
        with pytest.raises(aiohttp.ClientHttpProxyError) as error:
            await session.get("https://example.com/", proxy=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
        assert error.value.status == status
    assert len(requests) == 1
    assert requests[0].startswith(b"CONNECT example.com:443 ")
    assert payload_sizes == [len(body)]


@pytest.mark.parametrize("cloud", [False, True])
@pytest.mark.parametrize(
    "host,blocked", [("oast.pro", True), ("probe.OAST.PRO.", True), ("oast.pro.example.com", False)]
)
async def test_dns_refuses_listed_domains_before_resolution(host: str, blocked: bool, cloud: bool) -> None:
    with (
        override_settings(CLOUD_DEPLOYMENT="US" if cloud else None),
        patch(
            "socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 443))]
        ) as dns,
    ):
        if cloud and blocked:
            with pytest.raises(OSError, match="Domain not allowed"):
                await SharedDNSResolver().resolve(host, 443)
            dns.assert_not_called()
        else:
            assert (await SharedDNSResolver().resolve(host, 443))[0]["host"] == "192.0.2.1"
            assert dns.call_count == 1


@pytest.mark.parametrize("fail", [False, True])
def test_dns_capacity_survives_timeouts_and_recovers_after_lookup_completion(fail: bool) -> None:
    async def exercise() -> None:
        started = asyncio.Event()
        release = Event()
        lookups: list[str] = []

        def resolve(host: str, port: int, *_args, **kwargs) -> list:
            lookups.append(host)
            if len(lookups) == MAX_PENDING_DNS_LOOKUPS:
                loop.call_soon_threadsafe(started.set)
            if not release.wait(3):
                raise TimeoutError("DNS test was not released")
            if fail and host != "healthy.example.com":
                raise socket.gaierror("Synthetic lookup failure")
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

        with ThreadPoolExecutor(max_workers=8) as executor:
            loop = asyncio.get_running_loop()
            loop.set_default_executor(executor)
            try:
                with patch("socket.getaddrinfo", side_effect=resolve):
                    tasks = [
                        asyncio.create_task(SharedDNSResolver().resolve(f"blocked-{index}.example.com", 80))
                        for index in range(32)
                    ]
                    await asyncio.wait_for(started.wait(), timeout=1)
                    outcomes = await asyncio.gather(
                        *(asyncio.wait_for(task, timeout=0.1) for task in tasks),
                        return_exceptions=True,
                    )
                    assert sum(isinstance(value, TimeoutError) for value in outcomes) == MAX_PENDING_DNS_LOOKUPS
                    assert all(isinstance(value, OSError) for value in outcomes)
                    assert len(lookups) == MAX_PENDING_DNS_LOOKUPS
                    assert await asyncio.wait_for(loop.run_in_executor(None, lambda: True), timeout=1)
                    release.set()
                    completed = await asyncio.wait_for(
                        asyncio.gather(
                            *(SharedDNSResolver().resolve(host, 80) for host in tuple(lookups)), return_exceptions=True
                        ),
                        timeout=1,
                    )
                    assert all(isinstance(value, socket.gaierror if fail else list) for value in completed)
                    assert (await SharedDNSResolver().resolve("healthy.example.com", 80))[0]["host"] == "127.0.0.1"
            finally:
                release.set()

    asyncio.run(exercise())


async def test_shared_dns_lookup_survives_one_cancelled_caller() -> None:
    started = asyncio.Event()
    release = Event()
    lookups: list[str] = []
    loop = asyncio.get_running_loop()

    def resolve(host: str, port: int, *_args, **kwargs) -> list:
        lookups.append(host)
        loop.call_soon_threadsafe(started.set)
        if not release.wait(3):
            raise TimeoutError("DNS test was not released")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    with patch("socket.getaddrinfo", side_effect=resolve):
        first = asyncio.create_task(SharedDNSResolver().resolve("shared.example.com", 80))
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            second = asyncio.create_task(SharedDNSResolver().resolve("shared.example.com", 80))
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            release.set()
            assert (await asyncio.wait_for(second, timeout=1))[0]["host"] == "127.0.0.1"
            assert lookups == ["shared.example.com"]
        finally:
            release.set()
            await asyncio.gather(first, return_exceptions=True)


def test_completed_dns_lookup_does_not_retain_a_temporary_loop() -> None:
    async def resolve() -> weakref.ReferenceType[asyncio.AbstractEventLoop]:
        loop = weakref.ref(asyncio.get_running_loop())
        assert await SharedDNSResolver().resolve("temporary.example.com", 80)
        return loop

    with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))]):
        loop = asyncio.run(resolve())
    gc.collect()
    assert loop() is None


@pytest.mark.parametrize("workers", [1, MAX_PENDING_DNS_LOOKUPS])
def test_temporary_loop_dns_deadlines_keep_global_capacity_until_lookup_completion(workers: int) -> None:
    started: Queue[str] = Queue()
    release = Event()
    lookups: list[str] = []

    def resolve(
        host: str, port: int, *_args: object, **_kwargs: object
    ) -> list[tuple[int, int, int, str, tuple[str, int]]]:
        lookups.append(host)
        started.put(host)
        if not release.wait(5):
            raise TimeoutError("DNS test was not released")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    async def timed(host: str) -> list[ResolveResult]:
        async with asyncio.timeout(0.05):
            return await SharedDNSResolver().resolve(host, 443)

    with (
        ThreadPoolExecutor(max_workers=1) as callers,
        ThreadPoolExecutor(max_workers=workers) as executor,
        patch("posthog.egress.transport.async_client._dns_executor", executor),
        patch("socket.getaddrinfo", side_effect=resolve),
    ):
        try:
            for index in range(MAX_PENDING_DNS_LOOKUPS):
                host = f"temporary-{index}.example.com"
                request = callers.submit(async_to_sync(timed), host)
                if index < workers:
                    assert started.get(timeout=1) == host
                done, _ = wait({request}, timeout=1)
                assert request in done
                with pytest.raises(TimeoutError):
                    request.result()
            for _ in range(32):
                with pytest.raises(OSError, match="DNS capacity unavailable"):
                    async_to_sync(timed)("extra.example.com")
            assert len(lookups) == workers
        finally:
            release.set()
            executor.shutdown(wait=True)
    assert len(lookups) == MAX_PENDING_DNS_LOOKUPS
    with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]):
        assert async_to_sync(timed)("recovered.example.com")[0]["host"] == "127.0.0.1"


@pytest.mark.parametrize(
    "family,address,expected",
    [
        (socket.AF_INET, ("192.0.2.1", 443), "192.0.2.1"),
        (socket.AF_INET6, ("2001:db8::1", 443, 0, 0), "2001:db8::1"),
        (socket.AF_INET6, ("fe80::1", 443, 0, 3), "fe80::1%3"),
    ],
)
async def test_dns_results_preserve_address_family_and_ipv6_scope(
    family: socket.AddressFamily, address: tuple[str, int] | tuple[str, int, int, int], expected: str
) -> None:
    queries: list[tuple[str, int, int]] = []

    def resolve(
        host: str, port: int, *, family: socket.AddressFamily, type: int, flags: int
    ) -> list[tuple[int, int, int, str, tuple[str, int] | tuple[str, int, int, int]]]:
        queries.append((host, port, family))
        return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", address)]

    with (
        patch("socket.getaddrinfo", side_effect=resolve),
        patch("socket.getnameinfo", return_value=("fe80::1%3", "443")),
    ):
        assert await SharedDNSResolver().resolve("address.example.com", 443, family) == [
            {
                "hostname": "address.example.com",
                "host": expected,
                "port": 443,
                "family": family,
                "proto": socket.IPPROTO_TCP,
                "flags": socket.AI_NUMERICHOST | socket.AI_NUMERICSERV,
            }
        ]
    assert queries == [("address.example.com", 443, family)]


@pytest.mark.parametrize("setting", ["proxy", "proxy_auth", "combined"])
async def test_environment_proxy_rejects_explicit_proxy_settings_before_connect(setting: str) -> None:
    connected: list[str] = []

    async def serve(label: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        connected.append(label)
        try:
            await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=1)
            writer.write(b"HTTP/1.1 407 Proxy failure\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with (
        await asyncio.start_server(partial(serve, "environment"), "127.0.0.1", 0) as environment,
        await asyncio.start_server(partial(serve, "explicit"), "127.0.0.1", 0) as explicit,
        aiohttp.ClientSession(request_class=EnvironmentProxyRequest, trust_env=False) as session,
    ):
        with patch.dict(
            os.environ,
            {"https_proxy": f"http://127.0.0.1:{environment.sockets[0].getsockname()[1]}", "no_proxy": ""},
        ):
            with pytest.raises(aiohttp.ClientError, match="Explicit proxy settings"):
                await session.get(
                    "https://example.com/",
                    proxy=f"http://127.0.0.1:{explicit.sockets[0].getsockname()[1]}"
                    if setting in ("proxy", "combined")
                    else None,
                    proxy_auth=aiohttp.BasicAuth("synthetic-proxy", "synthetic-password")
                    if setting in ("proxy_auth", "combined")
                    else None,
                    proxy_headers={"Proxy-Authorization": "Basic synthetic-proxy-credential"}
                    if setting in ("proxy_headers", "combined")
                    else None,
                )
    assert connected == []


@pytest.mark.parametrize("scheme", ["http://", ""])
async def test_environment_proxy_is_selected_for_each_request_without_ambient_auth(scheme: str) -> None:
    received: list[tuple[bytes, dict[bytes, bytes]]] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=3)
            lines = raw.split(b"\r\n")
            headers = {key.lower(): value for key, value in (line.split(b": ", 1) for line in lines[1:] if line)}
            received.append((lines[0], headers))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n[]")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        direct = f"http://127.0.0.1:{port}/direct"
        proxied = f"http://localhost:{port}/proxied"
        credentials = "synthetic-user:synthetic-password@" if scheme else ""
        with (
            patch.dict(
                os.environ,
                {
                    "http_proxy": f"{scheme}{credentials}127.0.0.1:{port}",
                    "no_proxy": "127.0.0.1",
                },
            ),
            patch.object(aiohttp.ClientSession, "_get_netrc_auth", side_effect=AssertionError("netrc was read")),
        ):
            async with aiohttp.ClientSession(
                request_class=EnvironmentProxyRequest, trust_env=False, timeout=aiohttp.ClientTimeout(total=3)
            ) as session:
                for url in (direct, proxied, direct):
                    async with session.get(url, headers={"Authorization": "Bearer synthetic-token"}) as response:
                        assert await response.read() == b"[]"

    assert [line for line, _headers in received] == [
        b"GET /direct HTTP/1.1",
        f"GET {proxied} HTTP/1.1".encode(),
        b"GET /direct HTTP/1.1",
    ]
    assert all(headers[b"authorization"] == b"Bearer synthetic-token" for _line, headers in received)
    assert b"proxy-authorization" not in received[0][1]
    expected_auth = aiohttp.BasicAuth("synthetic-user", "synthetic-password").encode().encode() if scheme else None
    assert received[1][1].get(b"proxy-authorization") == expected_auth
    assert b"proxy-authorization" not in received[2][1]


@pytest.mark.parametrize("proxy", ["socks5://example.com:3128", "http://", "http://example.com:invalid"])
async def test_invalid_environment_proxy_fails_closed(proxy: str) -> None:
    with (
        patch.dict(os.environ, {"http_proxy": proxy, "no_proxy": ""}),
        patch.object(
            asyncio.BaseEventLoop, "create_connection", side_effect=AssertionError("Connection was attempted")
        ),
    ):
        async with aiohttp.ClientSession(request_class=EnvironmentProxyRequest, trust_env=False) as session:
            with pytest.raises(aiohttp.ClientError, match="^Invalid environment proxy$"):
                await session.get("http://example.com")


@pytest.mark.parametrize(
    "bundle", ["requests", "curl", "directory", "untrusted", "wrong_host", "system_only", "common_name_only"]
)
async def test_https_proxy_uses_verified_environment_ca_bundle(tmp_path: Path, bundle: str) -> None:
    cert = tmp_path / "ca.pem"
    key = tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-subj",
            "/CN=localhost",
            *([] if bundle == "common_name_only" else ["-addext", "subjectAltName=DNS:localhost"]),
            "-days",
            "1",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    ca_path = cert
    if bundle == "directory":
        ca_path = tmp_path / "certificates"
        ca_path.mkdir()
        (ca_path / "ca.pem").write_bytes(cert.read_bytes())
        subprocess.run(["openssl", "rehash", str(ca_path)], check=True, capture_output=True)
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(cert, key)
    received: list[bytes] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            received.append(await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=3))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n[]")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(serve, "127.0.0.1", 0, ssl=server_context) as server:
        host = "127.0.0.1" if bundle == "wrong_host" else "localhost"
        proxy = f"https://{host}:{server.sockets[0].getsockname()[1]}"
        requests_bundle = "" if bundle in ("curl", "untrusted", "system_only") else str(ca_path)
        curl_bundle = str(cert) if bundle == "curl" else ""
        if bundle == "requests":
            curl_bundle = str(tmp_path / "unused.pem")
        with patch.dict(
            os.environ,
            {
                "http_proxy": proxy,
                "no_proxy": "",
                "REQUESTS_CA_BUNDLE": requests_bundle,
                "CURL_CA_BUNDLE": curl_bundle,
                "SSL_CERT_FILE": str(cert) if bundle == "system_only" else "",
                "SSL_CERT_DIR": "",
            },
        ):
            if bundle == "directory":
                with pytest.raises(aiohttp.ClientError, match="^Invalid environment CA bundle$"):
                    environment_ssl_context()
                assert not received
                return
            with patch("aiohttp.connector._SSL_CONTEXT_VERIFIED", ssl.create_default_context()):
                async with aiohttp.ClientSession(
                    request_class=EnvironmentProxyRequest,
                    trust_env=False,
                    connector=NoDecompressionConnector(ssl=environment_ssl_context() or True),
                    timeout=aiohttp.ClientTimeout(total=3),
                ) as session:
                    if bundle in ("untrusted", "wrong_host", "system_only", "common_name_only"):
                        with pytest.raises(aiohttp.ClientConnectorCertificateError):
                            await session.get("http://upstream.example.com/resource")
                    else:
                        async with session.get("http://upstream.example.com/resource") as response:
                            assert await response.read() == b"[]"
    assert len(received) == (0 if bundle in ("untrusted", "wrong_host", "system_only", "common_name_only") else 1)
    if received:
        assert received[0].startswith(b"GET http://upstream.example.com/resource HTTP/1.1\r\n")


class _StubBudgetExhausted(EgressBudgetExhausted):
    pass


class _StubAsyncEgressClient(AsyncEgressClient):
    observability = MagicMock(spec=EgressObservability, **{"normalize_endpoint.return_value": "/"})
    egress_domain = "stub"

    def __init__(self, granted: bool | Exception) -> None:
        self._granted = granted
        self.recorded_exceptions: list[str] = []

    def _standard_headers(self) -> dict[str, str]:
        return {}

    async def _consume(self, scope: str, priority: Priority, source: str, url: str) -> bool:
        if isinstance(self._granted, Exception):
            raise self._granted
        return self._granted

    def _record_response(
        self, response: aiohttp.ClientResponse, *, source: str, scope: str | None, method: str, endpoint: str | None
    ) -> None:
        pass

    def _record_exception(self, *, source: str, scope: str | None, method: str, url: str, endpoint: str | None) -> None:
        self.recorded_exceptions.append(url)

    def _budget_exhausted_error(self, scope: str) -> _StubBudgetExhausted:
        return _StubBudgetExhausted("denied")


@contextmanager
def _captured_spans() -> Iterator[InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with patch("posthog.egress.transport.transport.tracer", provider.get_tracer("test")):
        yield exporter


def _fake_session(status: int = 200) -> AsyncMock:
    response = AsyncMock()
    response.status = status
    session = AsyncMock()
    session.request = AsyncMock(return_value=response)
    return session


async def test_async_base_raises_for_a_denied_sheddable_call() -> None:
    # Proves the denial rule the async base shares with the sync one — a BATCH call sees no exemption.
    client = _StubAsyncEgressClient(granted=False)
    session = _fake_session()

    raised = False
    try:
        await client.request(
            session, "GET", "https://example.com", source="test", scope="scope", priority=Priority.BATCH
        )
    except _StubBudgetExhausted:
        raised = True

    assert raised
    session.request.assert_not_called()


async def test_async_base_never_raises_for_a_denied_critical_call() -> None:
    client = _StubAsyncEgressClient(granted=False)
    session = _fake_session()

    await client.request(
        session, "GET", "https://example.com", source="test", scope="scope", priority=Priority.CRITICAL
    )

    session.request.assert_awaited_once()


@pytest.mark.parametrize("stage", ["admission", "request"])
@pytest.mark.parametrize("failure", [TimeoutError, aiohttp.ClientError])
async def test_async_base_records_a_total_deadline_timeout(stage: str, failure: type[Exception]) -> None:
    # aiohttp raises a bare TimeoutError when ClientTimeout.total expires, and only wraps the
    # connect phase into a ClientError, so catching ClientError alone loses the likeliest outage.
    client = _StubAsyncEgressClient(granted=failure() if stage == "admission" else True)
    session = _fake_session()
    session.request = AsyncMock(side_effect=failure())

    raised = False
    try:
        await client.request(
            session, "GET", "https://example.com", source="test", scope="scope", priority=Priority.NORMAL
        )
    except failure:
        raised = True

    assert raised
    assert client.recorded_exceptions == (["https://example.com"] if stage == "request" else [])


async def test_async_base_span_records_the_final_response_host() -> None:
    client = _StubAsyncEgressClient(granted=True)
    session = _fake_session(status=503)
    session.request.return_value.url = URL("https://redirected.example.com/final")

    with _captured_spans() as exporter:
        await client.request(
            session, "GET", "https://example.com/start", source="test", scope="scope", priority=Priority.NORMAL
        )

    span = exporter.get_finished_spans()[0]
    assert span.attributes is not None
    assert span.attributes["server.address"] == "redirected.example.com"
    assert span.attributes["http.response.status_code"] == 503
    assert span.status.status_code.name == "ERROR"


@pytest.mark.parametrize("granted", [True, False])
async def test_async_base_span_records_the_admission_decision(granted: bool) -> None:
    client = _StubAsyncEgressClient(granted=granted)

    with _captured_spans() as exporter:
        await client.request(
            _fake_session(), "GET", "https://example.com", source="test", scope="scope", priority=Priority.CRITICAL
        )

    attributes = exporter.get_finished_spans()[0].attributes
    assert attributes is not None
    assert attributes["egress.admission.granted"] is granted


async def test_async_base_span_marks_a_gate_error() -> None:
    client = _StubAsyncEgressClient(granted=True)
    session = _fake_session()

    with _captured_spans() as exporter, patch.object(client, "_consume", AsyncMock(side_effect=RuntimeError)):
        with pytest.raises(RuntimeError):
            await client.request(
                session, "GET", "https://example.com", source="test", scope="scope", priority=Priority.NORMAL
            )

    session.request.assert_not_called()
    span = exporter.get_finished_spans()[0]
    assert span.attributes is not None
    assert span.attributes["error.type"] == "RuntimeError"
    assert span.status.status_code.name == "ERROR"


async def test_async_base_refuses_a_call_with_no_scope() -> None:
    client = _StubAsyncEgressClient(granted=True)
    session = _fake_session()

    with pytest.raises(ValueError, match="stub egress call has no scope"):
        await client.request(session, "GET", "https://example.com", source="test", priority=Priority.NORMAL)

    session.request.assert_not_called()
