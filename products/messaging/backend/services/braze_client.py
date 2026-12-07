"""Client for the Braze REST API, used by the provider import. See https://www.braze.com/docs/api/basics/.

Calls go through the recorded `braze` egress domain. The customer owns the key and shares its limits with their own
integrations, so the import paces itself well under the documented limits and waits out a 429. Apart from starting
segment exports, which Braze prepares as files without changing the workspace, every call only reads.
"""

import json
import time
import zipfile
import tempfile
import http.client
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import IO, Any
from urllib.parse import urlsplit

from django.conf import settings

import requests

from posthog.dataclasses import frozen
from posthog.egress.braze import braze_request
from posthog.egress.braze.transport import braze_base_url
from posthog.security.pinned_requests import SSRFBlockedError, pinned_session

SOURCE = "messaging_provider_import"
DEFAULT_TIMEOUT_SECONDS = 30
# Most endpoints the import reads share 250,000 requests an hour, about 70 a second.
DEFAULT_INTERVAL_SECONDS = 0.1
# /users/export/ids allows 250 requests a minute on newer workspaces, so the import takes about half.
EXPORT_IDS_INTERVAL_SECONDS = 0.5
EXPORT_IDS_PATH = "/users/export/ids"
MAX_RATE_LIMIT_WAITS = 6
MAX_RATE_LIMIT_WAIT_SECONDS = 120
MAX_TRANSIENT_RETRIES = 3
TRANSIENT_RETRY_BASE_SECONDS = 2
MAX_IDS_PER_REQUEST = 50
# A segment export can take an hour or more for a large workspace.
EXPORT_POLL_FIRST_DELAY_SECONDS = 5
EXPORT_POLL_MAX_DELAY_SECONDS = 60
MAX_EXPORT_WAIT_SECONDS = 3 * 60 * 60
DOWNLOAD_TIMEOUT_SECONDS = 60
DOWNLOAD_CHUNK_BYTES = 64 * 1024
MAX_DOWNLOAD_BYTES = 1024 * 1024 * 1024
# Each read has its own timeout, so a server that trickles bytes needs a limit on the whole download too.
MAX_DOWNLOAD_SECONDS = 30 * 60
# What the files of one export may unpack to, so a file that unpacks far larger than it is can't fill the disk.
MAX_UNPACKED_BYTES = 4 * MAX_DOWNLOAD_BYTES
# A user Braze exports is far smaller, so a longer line isn't a user.
MAX_LINE_BYTES = 4 * 1024 * 1024
UNFOLLOWED_LINK_MESSAGE = "Braze sent a download link PostHog won't follow."
UNREADABLE_EXPORT_MESSAGE = "Braze's segment export isn't a file PostHog can read."


class BrazeAPIError(Exception):
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class BrazeKeyRejected(BrazeAPIError):
    """Braze doesn't know the key on this instance."""


class BrazeAccessDenied(BrazeAPIError):
    """Braze knows the key, but the key lacks the permission this endpoint needs."""


class BrazeRateLimited(BrazeAPIError):
    """Braze kept answering 429 after the client waited."""


class BrazeExportNotReady(BrazeAPIError):
    """Braze didn't finish a segment export in the time the import waits."""


class BrazeExportTooLarge(BrazeAPIError):
    """The export is larger than one import reads."""


class BrazeLinkRefused(BrazeAPIError):
    """Braze sent a download link PostHog won't follow, and another try gets a link like it."""


@frozen
class OffsetPage:
    items: list[dict[str, Any]]
    # None on the last page.
    next_offset: int | None


class _Pace:
    def __init__(self) -> None:
        self._next_at: dict[float, float] = {}

    def wait(self, interval: float) -> None:
        now = time.monotonic()
        next_at = self._next_at.get(interval, 0.0)
        if now < next_at:
            time.sleep(next_at - now)
        self._next_at[interval] = max(now, next_at) + interval


class BrazeClient:
    def __init__(
        self,
        instance: str,
        api_key: str,
        timeout: int = DEFAULT_TIMEOUT_SECONDS,
        max_rate_limit_waits: int = MAX_RATE_LIMIT_WAITS,
        max_transient_retries: int = MAX_TRANSIENT_RETRIES,
    ) -> None:
        self._instance = instance
        self._api_key = api_key
        self._timeout = timeout
        self._max_rate_limit_waits = max_rate_limit_waits
        self._max_transient_retries = max_transient_retries
        self._pace = _Pace()

    def __repr__(self) -> str:
        return f"BrazeClient({self._instance})"

    def get(self, path: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return self._send("GET", path, params=params)

    def post(self, path: str, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._send("POST", path, body=body)

    def offset_pages(
        self,
        path: str,
        items_key: str,
        params: Mapping[str, Any],
        *,
        limit: int,
        offset: int = 0,
    ) -> Iterator[OffsetPage]:
        """Pages of an endpoint that takes `limit` and `offset`, until a page comes back short."""
        while True:
            query: dict[str, Any] = {**params, "limit": limit}
            # The template and content block lists refuse an offset of 0.
            if offset:
                query["offset"] = offset
            body = self.get(path, query)
            items = body.get(items_key)
            if not isinstance(items, list):
                raise BrazeAPIError(f"Braze sent an unexpected response for {path}.")
            rows = [item for item in items if isinstance(item, dict)]
            offset += len(items)
            last = len(items) < limit
            yield OffsetPage(items=rows, next_offset=None if last else offset)
            if last:
                return

    def segments(self) -> Iterator[dict[str, Any]]:
        page = 0
        seen: set[str] = set()
        while True:
            body = self.get("/segments/list", {"page": page, "sort_direction": "asc"})
            segments = body.get("segments")
            if not isinstance(segments, list):
                raise BrazeAPIError("Braze sent an unexpected response for /segments/list.")
            fresh = [row for row in segments if isinstance(row, dict) and row.get("id") and row["id"] not in seen]
            # A page that repeats only segments already read would read the same pages forever.
            if not fresh:
                return
            for row in fresh:
                seen.add(row["id"])
                yield row
            page += 1

    def users_by_external_ids(self, external_ids: Sequence[str], fields: Sequence[str]) -> list[dict[str, Any]]:
        return self._users({"external_ids": list(external_ids), "fields_to_export": list(fields)})

    def user_by_braze_id(self, braze_id: str, fields: Sequence[str]) -> list[dict[str, Any]]:
        return self._users({"braze_id": braze_id, "fields_to_export": list(fields)})

    def _users(self, body: Mapping[str, Any]) -> list[dict[str, Any]]:
        users = self.post(EXPORT_IDS_PATH, body).get("users")
        return [user for user in users if isinstance(user, dict)] if isinstance(users, list) else []

    def start_segment_export(self, segment_id: str, fields: Sequence[str]) -> str | None:
        """Starts an export of a segment's users and returns the link the file appears at. None when the workspace
        sends exports to its own cloud storage, which PostHog can't read."""
        body = self.post(
            "/users/export/segment",
            {"segment_id": segment_id, "fields_to_export": list(fields), "output_format": "zip"},
        )
        url = body.get("url")
        return url if isinstance(url, str) and url else None

    @contextmanager
    def exported_users(self, url: str) -> Iterator[Iterator[dict[str, Any]]]:
        """The users in a segment export, once Braze has written its file to `url`."""
        with tempfile.TemporaryFile() as file:
            self._wait_and_download(url, file)
            try:
                archive = zipfile.ZipFile(file)
            except (zipfile.BadZipFile, OSError):
                raise BrazeAPIError(UNREADABLE_EXPORT_MESSAGE) from None
            with archive:
                yield _archive_users(archive)

    def _wait_and_download(self, url: str, file: IO[bytes]) -> None:
        deadline = time.monotonic() + MAX_EXPORT_WAIT_SECONDS
        delay: float = EXPORT_POLL_FIRST_DELAY_SECONDS
        retries_left = self._max_transient_retries
        while True:
            status = _download(self._instance, url, file)
            if status == 200:
                return
            # The link answers 403 or 404 until Braze has written the file.
            if status in (403, 404):
                pass
            elif status >= 500 and retries_left:
                retries_left -= 1
            else:
                raise BrazeAPIError(f"Braze's segment export returned HTTP {status}.", status_code=status)
            if time.monotonic() + delay > deadline:
                raise BrazeExportNotReady("Braze didn't finish its segment export in time.")
            time.sleep(delay)
            delay = min(delay * 2, EXPORT_POLL_MAX_DELAY_SECONDS)

    def _send(self, method: str, path: str, *, params: Any = None, body: Any = None) -> dict[str, Any]:
        waits = 0
        retries_left = self._max_transient_retries
        interval = EXPORT_IDS_INTERVAL_SECONDS if path == EXPORT_IDS_PATH else DEFAULT_INTERVAL_SECONDS
        while True:
            self._pace.wait(interval)
            try:
                response = braze_request(
                    method,
                    path,
                    instance=self._instance,
                    api_key=self._api_key,
                    source=SOURCE,
                    timeout=self._timeout,
                    params=params,
                    json=body,
                )
            except requests.RequestException as e:
                if retries_left:
                    retries_left -= 1
                    time.sleep(TRANSIENT_RETRY_BASE_SECONDS ** (self._max_transient_retries - retries_left))
                    continue
                # The exception text can hold the request's details, so only its type leaves this function.
                raise BrazeAPIError(f"Couldn't reach Braze ({type(e).__name__}).") from None
            if response.status_code == 429:
                if waits >= self._max_rate_limit_waits:
                    raise BrazeRateLimited("Braze asked PostHog to slow down.", status_code=429)
                time.sleep(_rate_limit_wait_seconds(response, waits))
                waits += 1
                continue
            if response.status_code >= 500 and retries_left:
                retries_left -= 1
                time.sleep(TRANSIENT_RETRY_BASE_SECONDS ** (self._max_transient_retries - retries_left))
                continue
            return _parse(response, path)


def _rate_limit_wait_seconds(response: requests.Response, waits: int) -> float:
    """Braze says how long to wait in `X-RateLimit-Retry-After` when it can, and otherwise when its limits reset in
    `X-RateLimit-Reset`. Without either the wait doubles."""
    try:
        seconds = float(response.headers["x-ratelimit-retry-after"])
    except (KeyError, ValueError):
        try:
            seconds = float(response.headers["x-ratelimit-reset"]) - time.time()
        except (KeyError, ValueError):
            seconds = float(2**waits)
    return min(max(seconds, 1.0), MAX_RATE_LIMIT_WAIT_SECONDS)


def _parse(response: requests.Response, path: str) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        body = None
    status = response.status_code
    if response.ok:
        if not isinstance(body, dict):
            raise BrazeAPIError(f"Braze sent a response PostHog couldn't read for {path}.", status_code=status)
        return body
    if status == 401:
        raise BrazeKeyRejected("Braze rejected the API key.", status_code=status)
    if status == 403:
        raise BrazeAccessDenied(f"Braze refused {path} for this API key.", status_code=status)
    raise BrazeAPIError(f"Braze returned HTTP {status} for {path}.", status_code=status)


def _download(instance: str, url: str, file: IO[bytes]) -> int:
    """Downloads `url` into `file` and returns the HTTP status. Only a 200 leaves anything in `file`."""
    # A stand-in for Braze in development serves its files from the API's own host.
    local = (settings.DEBUG or settings.TEST) and bool(settings.MESSAGING_BRAZE_API_URL)
    local = local and url.startswith(f"{braze_base_url(instance)}/")
    try:
        scheme = urlsplit(url).scheme
    except ValueError:
        raise BrazeLinkRefused(UNFOLLOWED_LINK_MESSAGE) from None
    if scheme != "https" and not local:
        raise BrazeLinkRefused(UNFOLLOWED_LINK_MESSAGE)
    file.seek(0)
    file.truncate()
    size = 0
    deadline = time.monotonic() + MAX_DOWNLOAD_SECONDS
    # The link itself grants access to everyone in the segment, so no message or chained exception holds it.
    try:
        with requests.Session() if local else pinned_session(url) as session:
            # Identity encoding, so the size limit counts the bytes as they arrive.
            with session.get(
                url,
                headers={"Accept-Encoding": "identity"},
                timeout=DOWNLOAD_TIMEOUT_SECONDS,
                allow_redirects=False,
                stream=True,
            ) as response:
                if response.status_code != 200:
                    return response.status_code
                for chunk in response.iter_content(DOWNLOAD_CHUNK_BYTES):
                    size += len(chunk)
                    if size > MAX_DOWNLOAD_BYTES:
                        raise BrazeExportTooLarge("Braze's segment export is larger than one import takes.")
                    if time.monotonic() > deadline:
                        raise BrazeAPIError("Braze's segment export took too long to download.")
                    file.write(chunk)
                stated = response.headers.get("Content-Length", "")
    except SSRFBlockedError:
        raise BrazeLinkRefused(UNFOLLOWED_LINK_MESSAGE) from None
    except (requests.RequestException, http.client.HTTPException, OSError) as e:
        raise BrazeAPIError(f"Couldn't download Braze's segment export ({type(e).__name__}).") from None
    if stated.isdigit() and size != int(stated):
        raise BrazeAPIError("Braze's segment export arrived incomplete.")
    file.seek(0)
    return 200


def _archive_users(archive: zipfile.ZipFile) -> Iterator[dict[str, Any]]:
    """Every user in the archive. Braze writes about one file per 5,000 users, each with one user per line."""
    unpacked = 0
    for member in archive.infolist():
        if member.is_dir():
            continue
        with archive.open(member) as part:
            while line := part.readline(MAX_LINE_BYTES + 1):
                unpacked += len(line)
                if len(line) > MAX_LINE_BYTES or unpacked > MAX_UNPACKED_BYTES:
                    raise BrazeExportTooLarge("Braze's segment export is larger than one import takes.")
                if not line.strip():
                    continue
                try:
                    user = json.loads(line)
                except ValueError:
                    raise BrazeAPIError(UNREADABLE_EXPORT_MESSAGE) from None
                if isinstance(user, dict):
                    yield user
