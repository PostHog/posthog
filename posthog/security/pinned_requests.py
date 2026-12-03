"""SSRF-hardened HTTP requests with DNS pinning.

``validate_url_and_pin_ips`` alone leaves a TOCTOU window: the hostname is
resolved once for validation and again when ``requests`` opens the connection,
so a rebinding DNS record can pass validation and still connect internally.
``PinnedIPAdapter`` closes that window by connecting to the exact IPs that were
validated, and ``pinned_request`` packages the validate → pin → send sequence
for callers that make one-shot requests to externally controlled URLs.
``pinned_session`` exposes the same sequence for callers that need to stream a
response, which requires the session to outlive the request call.

Redirects are never followed automatically — a redirect target has not been
validated. Callers that need to follow one must re-enter ``pinned_request``
with the new URL so every hop is validated and pinned.
"""

import ipaddress
import urllib.parse as urlparse
from collections.abc import Iterator
from contextlib import contextmanager

import idna
import requests
from requests.adapters import HTTPAdapter

from posthog.security.url_validation import validate_url_and_pin_ips


class SSRFBlockedError(Exception):
    """URL failed SSRF validation. The message is the block reason.

    `host_not_found` is True when DNS answered that the host does not exist or has no address,
    which a retry does not change.
    """

    def __init__(self, reason: str, *, host_not_found: bool = False) -> None:
        super().__init__(reason)
        self.host_not_found = host_not_found


def select_pinned_ip(
    pinned_ips: set[ipaddress.IPv4Address | ipaddress.IPv6Address],
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Choose which validated address to pin, preferring IPv4.

    Pinning replaces the resolver's own address selection, so picking an arbitrary member of the
    set can hand back an AAAA record on a host with no IPv6 route. That fails outright with
    "Network is unreachable" instead of falling back to the A record the way getaddrinfo ordering
    would, which is what happens on IPv4-only CI runners and in IPv4-only clusters. Within a family
    the lowest address wins, so a host with several records pins the same one every time and a
    failure reproduces instead of arriving intermittently as set iteration order shifts.

    Returns None for an empty set, meaning the caller should pin nothing.
    """
    ipv4 = [ip for ip in pinned_ips if ip.version == 4]
    if ipv4:
        return min(ipv4, key=lambda ip: int(ip))
    if pinned_ips:
        return min(pinned_ips, key=lambda ip: int(ip))
    return None


def canonical_host(hostname: str) -> str:
    """Return the host in the same ASCII form ``requests`` connects to.

    ``requests`` IDNA-encodes non-ASCII hosts before opening the connection
    (``éxample.com`` -> ``xn--xample-9ua.com``), so a pin stored under the raw
    Unicode host would never match the host seen in ``send()`` and the request
    would silently fall back to a fresh DNS lookup — reopening the rebinding
    window. Encoding both the stored pin and the lookup identically keeps the
    match, and the SSRF guarantee, intact.
    """
    host = hostname.lower()
    if host.isascii():
        return host
    try:
        return idna.encode(host, uts46=True).decode("ascii")
    except idna.IDNAError:
        # requests rejects such a host during URL prep and never reaches send();
        # keep the raw value so the map stays consistent if it somehow does.
        return host


class PinnedIPAdapter(HTTPAdapter):
    """
    Requests adapter that rewrites URLs to connect to pre-validated IPs,
    preventing DNS rebinding between validation and connection.

    For HTTPS, sets ``assert_hostname`` and ``server_hostname`` on the
    connection pool so TLS SNI and certificate verification use the
    original hostname (not the IP).

    NOT thread-safe — mount on a single-use ``requests.Session``.
    """

    def __init__(self) -> None:
        super().__init__()
        self._pin_map: dict[str, str] = {}
        self._current_original_host: str | None = None

    def pin(self, hostname: str, ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> None:
        self._pin_map[canonical_host(hostname)] = str(ip)

    def send(  # type: ignore[override]
        self,
        request: requests.PreparedRequest,
        stream: bool = False,
        timeout: None | float | tuple[float, float] = None,
        verify: bool | str = True,
        cert: None | str | tuple[str, str] = None,
        proxies: dict[str, str] | None = None,
    ) -> requests.Response:
        parsed = urlparse.urlparse(request.url or "")
        host = canonical_host(parsed.hostname or "")
        ip_str = self._pin_map.get(host)

        if ip_str is None:
            # Fail closed: an adapter that pinned at least one host must refuse a
            # request it can't match rather than let requests re-resolve DNS —
            # that re-resolution is the rebinding window pinning exists to close.
            # An empty map means pinning was intentionally skipped (e.g. the dev
            # SSRF bypass), so pass the request through untouched.
            if self._pin_map:
                raise SSRFBlockedError(f"No validated pin for host {host!r}; refusing to connect")
            self._current_original_host = None
            return super().send(request, stream=stream, timeout=timeout, verify=verify, cert=cert, proxies=proxies)

        self._current_original_host = host

        ip_netloc = f"[{ip_str}]" if ":" in ip_str else ip_str
        if parsed.port:
            ip_netloc = f"{ip_netloc}:{parsed.port}"

        request.url = urlparse.urlunparse((parsed.scheme, ip_netloc, parsed.path, parsed.params, parsed.query, ""))

        original_netloc = host
        if parsed.port:
            original_netloc = f"{host}:{parsed.port}"
        if request.headers is not None:
            request.headers["Host"] = original_netloc

        return super().send(request, stream=stream, timeout=timeout, verify=verify, cert=cert, proxies=proxies)

    def cert_verify(self, conn: object, url: str, verify: bool | str, cert: None | str | tuple[str, str]) -> None:
        super().cert_verify(conn, url, verify, cert)
        original = getattr(self, "_current_original_host", None)
        if original:
            # We mutate urllib3 pool internals intentionally — these attributes
            # exist at runtime (verified against urllib3 2.6.3) but aren't
            # visible to static type checkers.
            if hasattr(conn, "assert_hostname"):
                conn.assert_hostname = original  # ty: ignore[invalid-assignment]
            # Inject server_hostname into conn_kw so newly created connections
            # use the original hostname for TLS SNI (not the rewritten IP).
            # urllib3 passes **conn_kw to ConnectionCls.__init__, and
            # HTTPSConnection.connect() reads self.server_hostname for SNI.
            if hasattr(conn, "conn_kw") and isinstance(getattr(conn, "conn_kw", None), dict):
                conn.conn_kw["server_hostname"] = original  # ty: ignore[invalid-assignment]


@contextmanager
def pinned_session(url: str) -> Iterator[requests.Session]:
    """Yield a session whose connections are pinned to ``url``'s validated IPs.

    Raises ``SSRFBlockedError`` when the URL fails validation. Callers own the
    request and must pass ``allow_redirects=False`` — a redirect target has not
    been validated, so following one must re-enter this helper. Prefer
    ``pinned_request`` unless you need to stream the response, which requires the
    session to outlive the call.
    """
    verdict = validate_url_and_pin_ips(url)
    if not verdict.allowed:
        raise SSRFBlockedError(
            verdict.reason or "URL blocked by SSRF protection", host_not_found=verdict.host_not_found
        )

    adapter = PinnedIPAdapter()
    hostname = (urlparse.urlparse(url).hostname or "").lower()
    chosen_ip = select_pinned_ip(verdict.pinned_ips)
    if chosen_ip is not None:
        adapter.pin(hostname, chosen_ip)

    session = requests.Session()
    session.mount("http://", adapter)  # nosemgrep: request-session-with-http
    session.mount("https://", adapter)
    try:
        yield session
    finally:
        session.close()


def pinned_request(
    method: str,
    url: str,
    *,
    timeout: float | tuple[float, float],
    headers: dict[str, str] | None = None,
    json: object | None = None,
) -> requests.Response:
    """Send one SSRF-validated HTTP request over a connection pinned to the validated IPs.

    Never follows redirects. Raises ``SSRFBlockedError`` when the URL fails
    validation and lets ``requests.RequestException`` propagate on transport
    failures.
    """
    with pinned_session(url) as session:
        return session.request(method, url, headers=headers, json=json, timeout=timeout, allow_redirects=False)
