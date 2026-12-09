import socket
import struct
import threading
import contextlib
from collections.abc import Iterator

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
        "(Caused by ProxyError('Unable to connect to proxy', OSError('Tunnel connection failed: 429 Too Many Requests')))",
        "ProxyError('Unable to connect to proxy', OSError('Tunnel connection failed: 502 Bad gateway'))",
        "ProxyError('Unable to connect to proxy', OSError('Tunnel connection failed: 500 Internal Server Error'))",
        "Tunnel connection failed: 503 Service Unavailable",
        "Tunnel connection failed: 504 Gateway Timeout",
        "Error HTTPSConnectionPool(host='play.clickhouse.com', port=8443): Max retries exceeded with url: /? "
        "(Caused by ProxyError('Unable to connect to proxy', ConnectTimeoutError(None, 'Connection to 10.0.0.1 timed out. (connect timeout=10)')))",
        "HTTPSConnectionPool(host='login.example.com', port=443): Max retries exceeded with url: /oauth2/token "
        "(Caused by ProxyError('Unable to connect to proxy', NewConnectionError('<urllib3.connection.HTTPSConnection "
        "object at 0x7f>: Failed to establish a new connection: [Errno 111] Connection refused')))",
        "Error HTTPSConnectionPool(host='h', port=8443): Max retries exceeded with url: /? "
        "(Caused by ProxyError('Unable to connect to proxy', EgressProxyTunnelDropped(\"Proxy dropped the "
        "CONNECT: RemoteDisconnected('Remote end closed connection without response')\"))) executing HTTP "
        "request attempt 2",
        "HTTPSConnectionPool(host='api.mailjet.com', port=443): Max retries exceeded with url: "
        "/v3/REST/statcounters?Limit=1000 (Caused by SSLError(SSLEOFError(8, '[SSL: "
        "UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol (_ssl.c:1085)')))",
        "HTTPSConnectionPool(host='api.example.com', port=443): Max retries exceeded with url: /v1/things "
        "(Caused by SSLError(SSLEOFError(8, 'EOF occurred in violation of protocol (_ssl.c:2427)')))",
    ],
    ids=[
        "tunnel_429",
        "tunnel_502",
        "tunnel_500",
        "tunnel_503",
        "tunnel_504",
        "proxy_connect_timeout",
        "proxy_connect_refused",
        "proxy_dropped_connect",
        "tls_eof_in_tunnel",
        "tls_eof_in_tunnel_older_openssl_text",
    ],
)
def test_matches_transient_egress_proxy_failures(message: str) -> None:
    assert is_transient_egress_proxy_error(message)


@contextlib.contextmanager
def _local_proxy(behavior: str) -> Iterator[int]:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    if behavior == "refused":
        # Bound but not listening, so the kernel refuses the connection and no other process can take the port.
        with listener:
            yield port
        return
    listener.listen()
    accepted: list[socket.socket] = []

    def serve() -> None:
        with contextlib.suppress(OSError):
            connection, _ = listener.accept()
            accepted.append(connection)
            connection.recv(1024)
            if behavior == "opens_tunnel_then_resets":
                connection.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            if behavior == "hangs_up":
                connection.close()
            if behavior in ("resets", "opens_tunnel_then_resets"):
                connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                connection.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        listener.close()
        for connection in accepted:
            connection.close()
        thread.join()


@pytest.mark.parametrize(
    "behavior", ["refused", "unresolvable", "connect_timeout", "hangs_up", "resets", "never_answers"]
)
def test_matches_proxy_failures_in_the_wording_urllib3_builds(behavior: str) -> None:
    session = requests.Session()
    session.trust_env = False
    timeout = ConnectTimeoutError(None, "Connection to 127.0.0.1 timed out. (connect timeout=1)")
    injected_failure = {
        "connect_timeout": mock.patch.object(HTTPConnection, "_new_conn", side_effect=timeout),
        "unresolvable": mock.patch.object(
            socket, "getaddrinfo", side_effect=socket.gaierror(-2, "Name or service not known")
        ),
    }

    with (
        _local_proxy("refused" if behavior in injected_failure else behavior) as port,
        injected_failure.get(behavior, contextlib.nullcontext()),
    ):
        with pytest.raises(requests.exceptions.ProxyError) as raised:
            session.get("https://api.example.com/v1/things", proxies={"https": f"http://127.0.0.1:{port}"}, timeout=0.5)

    assert is_transient_egress_proxy_error(str(raised.value))


def test_does_not_blame_the_proxy_for_a_destination_reset_after_the_tunnel_opens() -> None:
    session = requests.Session()
    session.trust_env = False

    with _local_proxy("opens_tunnel_then_resets") as port:
        with pytest.raises(requests.exceptions.ConnectionError) as raised:
            session.get("https://api.example.com/v1/things", proxies={"https": f"http://127.0.0.1:{port}"}, timeout=0.5)

    assert not isinstance(raised.value, requests.exceptions.ProxyError)
    assert not is_transient_egress_proxy_error(str(raised.value))


@pytest.mark.parametrize(
    "message",
    [
        "ProxyError('Unable to connect to proxy', OSError('Tunnel connection failed: 407 Proxy Authentication Required'))",
        "Tunnel connection failed: 403 Forbidden",
        "429 Client Error: Too Many Requests for url: https://api.example.com/v1/things",
        "502 Server Error: Bad Gateway for url: https://api.example.com/v1/things",
        "HTTPSConnectionPool(host='api.example.com', port=443): Max retries exceeded with url: /v1/things "
        "(Caused by SSLError(SSLCertVerificationError(1, '[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify "
        "failed: self-signed certificate (_ssl.c:1032)')))",
    ],
    ids=[
        "proxy_auth_required",
        "tunnel_forbidden",
        "vendor_429",
        "vendor_502",
        "tls_certificate_verify_failed",
    ],
)
def test_does_not_match_deterministic_or_vendor_failures(message: str) -> None:
    assert not is_transient_egress_proxy_error(message)
