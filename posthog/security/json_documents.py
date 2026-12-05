"""Fetch a JSON document from a URL that someone outside PostHog controls.

OAuth client metadata, a client's JWKS and an OIDC issuer's discovery document all name a URL PostHog
must dereference. This module gives every such fetch the same protections: an HTTPS-only URL without
userinfo or a fragment, an SSRF check with the connection pinned to the validated address, no redirects,
a byte cap enforced both from Content-Length and while reading, and a total transfer deadline so a
slow-drip server can't hold a worker open.

Error messages name the document with `what` and never the address a host resolved to, so they are safe
to show to the person who published the URL.
"""

import json
import time
from urllib.parse import urlparse

import urllib3
import requests

from posthog.security.pinned_requests import SSRFBlockedError, pinned_session
from posthog.security.url_validation import UNRESOLVED_HOST_REASON


class JSONDocumentError(Exception):
    """The document couldn't be used. The message is safe to show to whoever published the URL."""


class JSONDocumentRejectedError(JSONDocumentError):
    """The URL or the document itself is unacceptable, so trying again won't help."""


class JSONDocumentFetchError(JSONDocumentError):
    """The server couldn't be reached or answered with an error, which can change on a retry."""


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
            raise JSONDocumentFetchError(f"{what} endpoint returned a redirect, and redirects are not allowed")

    try:
        with pinned_session(url) as session:
            try:
                response = session.get(
                    url,
                    timeout=timeout_seconds,
                    headers={"Accept": "application/json", "Accept-Encoding": "identity", "User-Agent": user_agent},
                    stream=True,
                    allow_redirects=False,
                    hooks={"response": [refuse_redirect]},
                )
            except requests.RequestException as e:
                # The exception text can carry the pinned IP and connection internals, so the message names
                # the kind of failure and the full exception stays on the chained cause.
                if isinstance(e, requests.Timeout):
                    raise JSONDocumentFetchError(f"{what} fetch timed out after {timeout_seconds:g} seconds") from e
                if isinstance(e, requests.exceptions.SSLError):
                    raise JSONDocumentFetchError(
                        f"{what} fetch failed: the TLS certificate could not be verified"
                    ) from e
                if isinstance(e, requests.ConnectionError):
                    raise JSONDocumentFetchError(f"{what} fetch failed: could not connect") from e
                raise JSONDocumentFetchError(f"{what} fetch failed") from e
            try:
                body = _read_body(response, what=what, max_size=max_size, timeout_seconds=timeout_seconds)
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


def _read_body(response: requests.Response, *, what: str, max_size: int, timeout_seconds: float) -> bytes:
    if response.is_redirect or response.is_permanent_redirect:
        raise JSONDocumentFetchError(f"{what} endpoint returned a redirect, and redirects are not allowed")
    if response.status_code != 200:
        raise JSONDocumentFetchError(f"{what} endpoint did not return HTTP 200")

    # A malformed Content-Length is ignored, and the size check while reading still applies.
    try:
        content_length = int(response.headers.get("Content-Length") or 0)
    except ValueError:
        content_length = 0
    if content_length > max_size:
        raise JSONDocumentRejectedError(f"{what} exceeds {max_size} byte limit")
    # Decoding a compressed body reads until it has output, which a slow server can stretch past the deadline.
    if response.headers.get("Content-Encoding", "identity").strip().lower() not in ("", "identity"):
        raise JSONDocumentRejectedError(f"{what} must not be compressed")

    # The per-read timeout alone lets a server that sends one byte just inside it keep the connection open
    # indefinitely. `read1` returns after a single socket read, so the deadline is checked as bytes arrive.
    deadline = time.monotonic() + timeout_seconds * 2
    chunks: list[bytes] = []
    bytes_read = 0
    try:
        while chunk := response.raw.read1(4096, decode_content=False):
            bytes_read += len(chunk)
            if bytes_read > max_size:
                raise JSONDocumentRejectedError(f"{what} exceeds {max_size} byte limit")
            chunks.append(chunk)
            if time.monotonic() > deadline:
                raise JSONDocumentFetchError(f"{what} fetch exceeded total time limit")
    # Reading `raw` directly skips the wrapping that turns urllib3's errors into requests' own.
    except (urllib3.exceptions.HTTPError, OSError) as e:
        if isinstance(e, urllib3.exceptions.ReadTimeoutError):
            raise JSONDocumentFetchError(f"{what} fetch timed out after {timeout_seconds:g} seconds") from e
        raise JSONDocumentFetchError(f"{what} fetch failed while reading the response") from e
    return b"".join(chunks)
