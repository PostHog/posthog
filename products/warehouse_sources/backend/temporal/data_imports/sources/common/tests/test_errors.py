import pytest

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
        "HTTPSConnectionPool(host='api.mailjet.com', port=443): Max retries exceeded with url: "
        "/v3/REST/statcounters?Limit=1000 (Caused by SSLError(SSLEOFError(8, '[SSL: "
        "UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol (_ssl.c:1085)')))",
        "HTTPSConnectionPool(host='api.example.com', port=443): Max retries exceeded with url: /v1/things "
        "(Caused by SSLError(SSLEOFError(8, 'EOF occurred in violation of protocol (_ssl.c:2427)')))",
    ],
    ids=[
        "tunnel_429",
        "tunnel_502",
        "tunnel_503",
        "tunnel_504",
        "proxy_connect_timeout",
        "proxy_connect_refused",
        "proxy_connect_remote_disconnected",
        "tls_eof_in_tunnel",
        "tls_eof_in_tunnel_older_openssl_text",
    ],
)
def test_matches_transient_egress_proxy_failures(message: str) -> None:
    assert is_transient_egress_proxy_error(message)


@pytest.mark.parametrize(
    "message",
    [
        "ProxyError('Cannot connect to proxy.', OSError('Tunnel connection failed: 407 Proxy Authentication Required'))",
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
