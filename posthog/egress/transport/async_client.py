import os
import ssl
import socket
import asyncio
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from functools import partial
from typing import Any
from weakref import WeakKeyDictionary

import aiohttp
import requests
import structlog
from aiohttp.abc import ResolveResult
from aiohttp.client_proto import ResponseHandler
from aiohttp.helpers import strip_auth_from_url
from aiohttp.typedefs import LooseHeaders
from urllib3.util.ssl_ import create_urllib3_context
from yarl import URL

from posthog.cloud_utils import is_cloud
from posthog.security.oob_domains import matched_oob_domain

logger = structlog.get_logger(__name__)

MAX_PENDING_DNS_LOOKUPS = 4
MAX_SYNC_EGRESS_CALLS = 4
MAX_PENDING_QUOTA_WRITES = 2
_sync_executor = ThreadPoolExecutor(max_workers=MAX_SYNC_EGRESS_CALLS, thread_name_prefix="egress-cache")
_sync_capacity = threading.BoundedSemaphore(MAX_SYNC_EGRESS_CALLS)
_sync_team: ContextVar[int | None] = ContextVar("egress_sync_team", default=None)
_sync_teams: set[int] = set()
_sync_teams_lock = threading.Lock()
_quota_executor = ThreadPoolExecutor(max_workers=MAX_PENDING_QUOTA_WRITES, thread_name_prefix="egress-quota")
_quota_capacity = threading.BoundedSemaphore(MAX_PENDING_QUOTA_WRITES)
_quota_pending: dict[str, Callable[[], bool | None] | None] = {}
_quota_lock = threading.Lock()
_dns_executor = ThreadPoolExecutor(max_workers=MAX_PENDING_DNS_LOOKUPS, thread_name_prefix="egress-dns")
_dns_capacity = threading.BoundedSemaphore(MAX_PENDING_DNS_LOOKUPS)
_DNSKey = tuple[str, int, socket.AddressFamily]
_dns_tasks: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[_DNSKey, asyncio.Task[list[ResolveResult]]]] = (
    WeakKeyDictionary()
)
_dns_lock = threading.Lock()


@contextmanager
def sync_egress_team(team_id: int) -> Iterator[None]:
    token = _sync_team.set(team_id)
    try:
        yield
    finally:
        _sync_team.reset(token)


async def _wait_for_worker[T](future: Future[T]) -> T:
    wrapped = asyncio.wrap_future(future)
    wrapped.add_done_callback(lambda completed: None if completed.cancelled() else completed.exception())
    return await asyncio.shield(wrapped)


def _queue_quota_write(key: str, function: Callable[[], bool | None]) -> bool:
    def drain() -> None:
        try:
            while True:
                with _quota_lock:
                    pending = _quota_pending[key]
                    _quota_pending[key] = None
                if pending is not None:
                    try:
                        pending()
                    except Exception:
                        pass
                with _quota_lock:
                    if _quota_pending[key] is None:
                        del _quota_pending[key]
                        _quota_capacity.release()
                        return
        except BaseException:
            with _quota_lock:
                _quota_pending.pop(key, None)
                _quota_capacity.release()
            raise

    with _quota_lock:
        if key in _quota_pending:
            _quota_pending[key] = function
            return True
        if not _quota_capacity.acquire(blocking=False):
            return False
        _quota_pending[key] = function
        try:
            _quota_executor.submit(drain)
        except BaseException:
            del _quota_pending[key]
            _quota_capacity.release()
            raise
    return True


async def run_sync_egress(function: Callable[[], bool | None], *, write_key: str | None = None) -> bool | None:
    context = copy_context()
    team_id = _sync_team.get()

    def invoke() -> bool | None:
        return context.run(function)

    if write_key is not None:
        return _queue_quota_write(write_key, invoke)
    if not _sync_capacity.acquire(blocking=False):
        raise aiohttp.ClientError("Egress cache capacity unavailable")
    if team_id is not None:
        with _sync_teams_lock:
            if team_id in _sync_teams:
                _sync_capacity.release()
                raise aiohttp.ClientError("Egress team admission capacity unavailable")
            _sync_teams.add(team_id)

    def release() -> None:
        if team_id is not None:
            with _sync_teams_lock:
                _sync_teams.remove(team_id)
        _sync_capacity.release()

    try:
        future = _sync_executor.submit(invoke)
    except BaseException:
        release()
        raise
    future.add_done_callback(lambda _future: release())
    return await _wait_for_worker(future)


def _resolve_dns(host: str, port: int, family: socket.AddressFamily) -> list[ResolveResult]:
    if is_cloud() and (domain := matched_oob_domain(host)) is not None:
        logger.info("security.oob_domain_seen", domain=domain, guard="egress_dns")
        raise OSError("Domain not allowed")
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, family=family, flags=socket.AI_ADDRCONFIG)
    hosts: list[ResolveResult] = []
    for resolved_family, _, proto, _, address in infos:
        if resolved_family == socket.AF_INET6 and len(address) < 3:
            continue
        resolved_host, resolved_port = address[:2]
        if not isinstance(resolved_host, str) or not isinstance(resolved_port, int):
            raise OSError("Invalid DNS address")
        if resolved_family == socket.AF_INET6 and len(address) == 4 and address[3]:
            resolved_host, port_text = socket.getnameinfo(address, socket.NI_NUMERICHOST | socket.NI_NUMERICSERV)
            resolved_port = int(port_text)
        hosts.append(
            ResolveResult(
                hostname=host,
                host=resolved_host,
                port=resolved_port,
                family=resolved_family,
                proto=proto,
                flags=socket.AI_NUMERICHOST | socket.AI_NUMERICSERV,
            )
        )
    return hosts


class SharedDNSResolver(aiohttp.abc.AbstractResolver):
    def __init__(self) -> None:
        with _dns_lock:
            self._pending = _dns_tasks.setdefault(asyncio.get_running_loop(), {})

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        key = (host, port, family)
        task = self._pending.get(key)
        if task is None:
            if not _dns_capacity.acquire(blocking=False):
                raise OSError("DNS capacity unavailable")
            try:
                future = _dns_executor.submit(_resolve_dns, host, port, family)
            except BaseException:
                _dns_capacity.release()
                raise
            future.add_done_callback(lambda _future: _dns_capacity.release())
            task = asyncio.create_task(_wait_for_worker(future))
            self._pending[key] = task
            task.add_done_callback(partial(self._completed, key))
        return await asyncio.shield(task)

    def _completed(self, key: _DNSKey, task: asyncio.Task[list[ResolveResult]]) -> None:
        self._pending.pop(key, None)
        if not task.cancelled():
            task.exception()

    async def close(self) -> None:
        pass


def environment_ssl_context() -> ssl.SSLContext:
    ca_bundle = (
        os.environ.get("REQUESTS_CA_BUNDLE")
        or os.environ.get("CURL_CA_BUNDLE")
        or requests.utils.DEFAULT_CA_BUNDLE_PATH
    )
    try:
        context = create_urllib3_context()
        context.load_verify_locations(cafile=ca_bundle)
        return context
    except (OSError, ValueError):
        raise aiohttp.ClientError("Invalid environment CA bundle") from None


class _NoDecompressionResponseHandler(ResponseHandler):
    def set_response_params(self, *, auto_decompress: bool = True, **kwargs: Any) -> None:
        super().set_response_params(auto_decompress=False, **kwargs)


class NoDecompressionConnector(aiohttp.TCPConnector):
    def __init__(
        self, *, ssl: ssl.SSLContext | bool = True, resolver: aiohttp.abc.AbstractResolver | None = None
    ) -> None:
        super().__init__(ssl=ssl, resolver=resolver)
        protocol_class: type[ResponseHandler] = _NoDecompressionResponseHandler
        self._factory = partial(protocol_class, loop=self._loop)


class EnvironmentProxyRequest(aiohttp.ClientRequest):
    def update_proxy(
        self, proxy: URL | None, proxy_auth: aiohttp.BasicAuth | None, proxy_headers: LooseHeaders | None
    ) -> None:
        if proxy is not None or proxy_auth is not None or proxy_headers is not None:
            raise aiohttp.ClientError("Explicit proxy settings are not supported by EnvironmentProxyRequest")
        url = str(self.url)
        selected = requests.utils.select_proxy(url, requests.utils.get_environ_proxies(url))
        try:
            selected_url, selected_auth = (
                strip_auth_from_url(URL(requests.utils.prepend_scheme_if_needed(selected, "http")))
                if selected
                else (None, None)
            )
            if selected_url is not None and (
                selected_url.scheme not in ("http", "https") or not selected_url.host or selected_url.port is None
            ):
                raise ValueError
        except ValueError:
            raise aiohttp.ClientError("Invalid environment proxy") from None
        super().update_proxy(selected_url, selected_auth, proxy_headers)
