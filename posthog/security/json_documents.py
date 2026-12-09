"""Fetch a JSON document from a URL that someone outside PostHog controls.

OAuth client metadata, a client's JWKS and an OIDC issuer's discovery document all name a URL PostHog
must dereference. This module gives every such fetch the same protections: an HTTPS-only URL without
userinfo or a fragment, an SSRF check with the connection pinned to the validated address, no redirects,
a byte cap enforced both from Content-Length and while reading, and a total deadline over the handshake,
headers and body so a slow-drip server can't hold a worker open.

Error messages name the document with `what` and never the address a host resolved to, so they are safe
to show to the person who published the URL.
"""

import os
import json
import socket
import threading
import contextlib
from contextvars import ContextVar
from typing import Any, cast
from urllib.parse import urlparse

import urllib3
import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection

from posthog.security.pinned_requests import SSRFBlockedError, pinned_session
from posthog.security.url_validation import UNRESOLVED_HOST_REASON


class JSONDocumentError(Exception):
    """The document couldn't be used. The message is safe to show to whoever published the URL."""


class JSONDocumentRejectedError(JSONDocumentError):
    """The URL or the document itself is unacceptable, so trying again won't help."""


class JSONDocumentFetchError(JSONDocumentError):
    """The server couldn't be reached or answered with an error, which can change on a retry. `status_code` is
    the HTTP status when the server answered."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def url_without_query(url: str) -> str:
    """The URL without its query string or fragment, which can hold a signature, for messages and logs."""
    return urlparse(url)._replace(query="", fragment="").geturl()


def public_block_reason(what: str, reason: str | None) -> str:
    """The reason an SSRF check refused a URL, in words safe to show its publisher.

    Never the raw reason: it can name the address a host resolved to, which would make these errors an
    oracle for DNS answers inside our network.
    """
    if reason == UNRESOLVED_HOST_REASON:
        return f"{what} host name does not resolve"
    return f"{what} host is not a public internet address"


def https_document_url_error(url: str | None, *, what: str) -> str | None:
    """Why `url` can't name a document PostHog fetches, or None. A string-only check, with no DNS lookup."""
    if not url or not url.startswith("https://"):
        return f"{what} must use HTTPS"
    try:
        parsed = urlparse(url)
    except ValueError:
        return "Invalid URL"
    if parsed.fragment:
        return f"{what} must not contain a fragment"
    if parsed.username or parsed.password:
        return f"{what} must not contain userinfo"
    return None


class _FetchDeadline:
    """Shuts down every socket a fetch opened once its time is up.

    A read timeout restarts on every byte, so a server that sends one byte at a time could otherwise hold the
    connection through the TLS handshake, the headers or the body for as long as it likes.
    """

    def __init__(self, seconds: float) -> None:
        self.expired = False
        self._closed = False
        self._handles: list[socket.socket] = []
        self._lock = threading.Lock()
        self._timer = threading.Timer(seconds, self._expire)
        self._timer.daemon = True

    def __enter__(self) -> "_FetchDeadline":
        self._token = _current_deadline.set(self)
        self._timer.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._timer.cancel()
        with self._lock:
            self._closed = True
            for handle in self._handles:
                handle.close()
        _current_deadline.reset(self._token)

    def track(self, sock: socket.socket) -> None:
        """Watch a new TCP connection through a duplicate of its descriptor. Wrapping the connection in TLS, for
        the document host or for an https:// proxy, detaches `sock`, but the duplicate still names the same
        connection, and shutting it down ends every read on it, including one inside a TLS handshake."""
        handle = socket.socket(fileno=os.dup(sock.fileno()))
        with self._lock:
            if self._closed:
                handle.close()
                return
            self._handles.append(handle)
            if self.expired:
                _shut_down(handle)

    def _expire(self) -> None:
        with self._lock:
            if self._closed:
                return
            self.expired = True
            for handle in self._handles:
                _shut_down(handle)


def _shut_down(handle: socket.socket) -> None:
    with contextlib.suppress(OSError):
        handle.shutdown(socket.SHUT_RDWR)


_current_deadline: ContextVar[_FetchDeadline | None] = ContextVar("json_document_fetch_deadline", default=None)


def _track_new_socket(sock: socket.socket) -> socket.socket:
    deadline = _current_deadline.get()
    if deadline is not None:
        deadline.track(sock)
    return sock


class _DeadlineHTTPConnection(HTTPConnection):
    def _new_conn(self) -> socket.socket:
        return _track_new_socket(super()._new_conn())


class _DeadlineHTTPSConnection(HTTPSConnection):
    def _new_conn(self) -> socket.socket:
        return _track_new_socket(super()._new_conn())


class _DeadlineHTTPConnectionPool(urllib3.HTTPConnectionPool):
    ConnectionCls = _DeadlineHTTPConnection


class _DeadlineHTTPSConnectionPool(urllib3.HTTPSConnectionPool):
    ConnectionCls = _DeadlineHTTPSConnection


_DEADLINE_POOL_CLASSES = {"http": _DeadlineHTTPConnectionPool, "https": _DeadlineHTTPSConnectionPool}


def _watch_connections(adapter: HTTPAdapter) -> None:
    """Make every connection the adapter opens register its socket with the fetch's deadline, directly or through
    an HTTP proxy such as the egress proxy that `HTTPS_PROXY` names, for which requests builds a separate manager."""
    adapter.poolmanager.pool_classes_by_scheme = _DEADLINE_POOL_CLASSES
    proxy_manager_for = adapter.proxy_manager_for

    def watched_proxy_manager_for(proxy: str, **proxy_kwargs: Any) -> urllib3.ProxyManager:
        manager = proxy_manager_for(proxy, **proxy_kwargs)
        manager.pool_classes_by_scheme = _DEADLINE_POOL_CLASSES
        return manager

    adapter.proxy_manager_for = watched_proxy_manager_for  # type: ignore[method-assign]  # ty: ignore[invalid-assignment]


def _trim_response_headers(adapter: HTTPAdapter) -> None:
    """Drop the headers requests parses while it builds the response, before any size check runs: every
    Set-Cookie, and repeated Content-Type values, which requests joins and parses for a charset. A document
    fetch needs no cookies and decodes the raw bytes itself, and parsing many large headers takes far more memory
    than the headers themselves. Repeats that disagree leave no Content-Type, so a caller that requires a media
    type refuses the response."""
    build_response = adapter.build_response

    def build_trimmed_response(req: requests.PreparedRequest, resp: Any) -> requests.Response:
        resp.headers.discard("Set-Cookie")
        content_types = resp.headers.getlist("Content-Type")
        if len(content_types) > 1:
            resp.headers.discard("Content-Type")
            if len(set(content_types)) == 1:
                resp.headers["Content-Type"] = content_types[0]
        # requests reads cookies from the http.client message, not from urllib3's copy of the headers.
        original = getattr(resp, "_original_response", None)
        if original is not None:
            del original.msg["Set-Cookie"]
        return build_response(req, resp)

    adapter.build_response = build_trimmed_response  # type: ignore[method-assign]  # ty: ignore[invalid-assignment]


def _without_credentials(request: requests.PreparedRequest) -> requests.PreparedRequest:
    """Passed as `auth`, because without one requests adds any `.netrc` login, which would go to the URL's owner."""
    return request


def fetch_json_document(
    url: str, *, what: str, max_size: int, timeout_seconds: float, user_agent: str
) -> tuple[dict, requests.Response]:
    """Fetch `url` and return its JSON object and the closed response, whose headers stay readable.

    Raises `JSONDocumentRejectedError` for an unsafe URL or an oversized or invalid body, and
    `JSONDocumentFetchError` for network and HTTP failures.
    """
    error = https_document_url_error(url, what=what)
    if error:
        raise JSONDocumentRejectedError(error)

    def refuse_redirect(response: requests.Response, *args: object, **kwargs: object) -> None:
        # Requests reads a redirect's whole body to prepare `Response.next`, even with redirects off, before
        # `get` returns. A response hook runs first, so the body is never read.
        if response.is_redirect or response.is_permanent_redirect:
            response.close()
            raise JSONDocumentFetchError(
                f"{what} endpoint returned a redirect, and redirects are not allowed", status_code=response.status_code
            )

    try:
        with _FetchDeadline(timeout_seconds * 2) as deadline, pinned_session(url) as session:
            adapter = cast(HTTPAdapter, session.get_adapter(url))
            _watch_connections(adapter)
            _trim_response_headers(adapter)
            try:
                response = session.get(
                    url,
                    timeout=timeout_seconds,
                    auth=_without_credentials,
                    headers={"Accept": "application/json", "Accept-Encoding": "identity", "User-Agent": user_agent},
                    stream=True,
                    allow_redirects=False,
                    hooks={"response": [refuse_redirect]},
                )
            except requests.RequestException as e:
                raise _request_error(e, what=what, timeout_seconds=timeout_seconds, deadline=deadline) from e
            try:
                body = _read_body(response, what=what, max_size=max_size, deadline=deadline)
            finally:
                response.close()
    except SSRFBlockedError as e:
        raise JSONDocumentRejectedError(public_block_reason(what, str(e))) from e

    try:
        parsed = json.loads(body)
    except (ValueError, RecursionError) as e:
        raise JSONDocumentRejectedError(f"{what} is not valid JSON") from e
    if not isinstance(parsed, dict):
        raise JSONDocumentRejectedError(f"{what} must be a JSON object")
    return parsed, response


def _request_error(
    error: requests.RequestException, *, what: str, timeout_seconds: float, deadline: _FetchDeadline
) -> JSONDocumentFetchError:
    """The error for a request that failed before its body. The exception text can carry the pinned IP and
    connection internals, so the message names only the kind of failure and the caller chains the exception."""
    if deadline.expired:
        return JSONDocumentFetchError(f"{what} fetch exceeded total time limit")
    if isinstance(error, requests.Timeout):
        return JSONDocumentFetchError(f"{what} fetch timed out after {timeout_seconds:g} seconds")
    if isinstance(error, requests.exceptions.SSLError):
        return JSONDocumentFetchError(f"{what} fetch failed: the TLS certificate could not be verified")
    if isinstance(error, requests.ConnectionError):
        return JSONDocumentFetchError(f"{what} fetch failed: could not connect")
    return JSONDocumentFetchError(f"{what} fetch failed")


def _check_headers(response: requests.Response, *, what: str, max_size: int) -> None:
    """Refuse a response by its status and headers before reading its body.

    A malformed Content-Length is ignored, because the size check while reading still applies. A compressed body
    is refused, because decoding reads until it has output, which a slow server can stretch past the deadline.
    """
    if response.status_code != 200:
        raise JSONDocumentFetchError(f"{what} endpoint did not return HTTP 200", status_code=response.status_code)
    try:
        content_length = int(response.headers.get("Content-Length") or 0)
    except ValueError:
        content_length = 0
    if content_length > max_size:
        raise JSONDocumentRejectedError(f"{what} exceeds {max_size} byte limit")
    if response.headers.get("Content-Encoding", "identity").strip().lower() not in ("", "identity"):
        raise JSONDocumentRejectedError(f"{what} must not be compressed")


def _read_body(response: requests.Response, *, what: str, max_size: int, deadline: _FetchDeadline) -> bytes:
    _check_headers(response, what=what, max_size=max_size)
    chunks: list[bytes] = []
    bytes_read = 0
    try:
        while chunk := response.raw.read1(4096, decode_content=False):
            bytes_read += len(chunk)
            if bytes_read > max_size:
                raise JSONDocumentRejectedError(f"{what} exceeds {max_size} byte limit")
            chunks.append(chunk)
    # Reading `raw` directly skips the wrapping that turns urllib3's errors into requests' own. A chunk length
    # too large for the platform raises OverflowError.
    except (urllib3.exceptions.HTTPError, OSError, OverflowError) as e:
        if deadline.expired:
            raise JSONDocumentFetchError(f"{what} fetch exceeded total time limit") from e
        if isinstance(e, urllib3.exceptions.ReadTimeoutError):
            raise JSONDocumentFetchError(f"{what} fetch timed out") from e
        raise JSONDocumentFetchError(f"{what} fetch failed while reading the response") from e
    # A socket shut down at the deadline reads as the end of the body.
    if deadline.expired:
        raise JSONDocumentFetchError(f"{what} fetch exceeded total time limit")
    return b"".join(chunks)
