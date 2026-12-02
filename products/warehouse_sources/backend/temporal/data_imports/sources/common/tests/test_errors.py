import socket
import contextlib

import pytest
from unittest import mock

import requests
from urllib3.connection import HTTPConnection
from urllib3.exceptions import ConnectTimeoutError

from products.warehouse_sources.backend.temporal.data_imports.sources.common.errors import (
    is_transient_egress_proxy_error,
)


@pytest.mark.parametrize(
    "message",
    [
        "HTTPSConnectionPool(host='api.example.com', port=443): Max retries exceeded with url: /v1/things "
        "(Caused by ProxyError('Cannot connect to proxy.', OSError('Tunnel connection failed: 429 Too Many Requests')))",
        "ProxyError('Cannot connect to proxy.', OSError('Tunnel connection failed: 502 Bad gateway'))",
        "Tunnel connection failed: 503 Service Unavailable",
        "Tunnel connection failed: 504 Gateway Timeout",
        "Error HTTPSConnectionPool(host='play.clickhouse.com', port=8443): Max retries exceeded with url: /? "
        "(Caused by ProxyError('Cannot connect to proxy.', TimeoutError('timed out')))",
        "HTTPSConnectionPool(host='login.example.com', port=443): Max retries exceeded with url: /oauth2/token "
        "(Caused by ProxyError('Cannot connect to proxy.', NewConnectionError('<urllib3.connection.HTTPSConnection "
        "object at 0x7f>: Failed to establish a new connection: [Errno 111] Connection refused')))",
        "Error HTTPSConnectionPool(host='h', port=8443): Max retries exceeded with url: /? "
        "(Caused by ProxyError('Cannot connect to proxy.', RemoteDisconnected('Remote end closed "
        "connection without response'))) executing HTTP request attempt 2",
    ],
    ids=[
        "tunnel_429",
        "tunnel_502",
        "tunnel_503",
        "tunnel_504",
        "proxy_connect_timeout",
        "proxy_connect_refused",
        "proxy_connect_remote_disconnected",
    ],
)
def test_matches_transient_egress_proxy_failures(message: str) -> None:
    assert is_transient_egress_proxy_error(message)


def _closed_local_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


@pytest.mark.parametrize(
    "connect_error",
    [None, ConnectTimeoutError(None, "Connection to 127.0.0.1 timed out. (connect timeout=1)")],
    ids=["refused", "connect_timeout"],
)
def test_matches_proxy_failures_in_the_wording_urllib3_builds(connect_error: Exception | None) -> None:
    session = requests.Session()
    session.trust_env = False
    proxies = {"https": f"http://127.0.0.1:{_closed_local_port()}"}

    with (
        mock.patch.object(HTTPConnection, "_new_conn", side_effect=connect_error)
        if connect_error
        else contextlib.nullcontext()
    ):
        with pytest.raises(requests.exceptions.ProxyError) as raised:
            session.get("https://api.example.com/v1/things", proxies=proxies, timeout=1)

    assert is_transient_egress_proxy_error(str(raised.value))


@pytest.mark.parametrize(
    "message",
    [
        "ProxyError('Cannot connect to proxy.', OSError('Tunnel connection failed: 407 Proxy Authentication Required'))",
        "Tunnel connection failed: 403 Forbidden",
        "429 Client Error: Too Many Requests for url: https://api.example.com/v1/things",
        "502 Server Error: Bad Gateway for url: https://api.example.com/v1/things",
    ],
    ids=["proxy_auth_required", "tunnel_forbidden", "vendor_429", "vendor_502"],
)
def test_does_not_match_deterministic_or_vendor_failures(message: str) -> None:
    assert not is_transient_egress_proxy_error(message)
