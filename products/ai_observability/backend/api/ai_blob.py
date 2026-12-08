import re
import threading
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, cast

from django.conf import settings
from django.http import HttpRequest, HttpResponse, StreamingHttpResponse
from django.utils.cache import get_conditional_response

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework.throttling import BaseThrottle

from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.streaming import ClosableAsyncStream, streaming_response
from posthog.models.uploaded_media import is_inline_safe_content_type
from posthog.rate_limit import AIBlobBurstThrottle, AIBlobSustainedThrottle
from posthog.storage import object_storage
from posthog.storage.object_storage import ObjectStorageRangeNotSatisfiable, StoredObjectStream

from products.access_control.backend.facade.api import (
    get_restricted_properties_with_group_type_index_for_team,
    property_key_overlaps_restriction,
    split_restricted_property_names,
)
from products.ai_observability.backend.ai_blobs import blob_key
from products.ai_observability.backend.facade.limits import get_ai_event_limits

if TYPE_CHECKING:
    from posthog.models import User

# The sender of an event declares a blob's type, so only exact types a browser renders without
# running script are served inline. Images beyond these come from the uploaded media allowlist.
INLINE_MIMES = frozenset(
    {
        "image/heic",
        "image/heif",
        "audio/mpeg",
        "audio/mp3",
        "audio/mp4",
        "audio/aac",
        "audio/ogg",
        "audio/opus",
        "audio/wav",
        "audio/x-wav",
        "audio/webm",
        "audio/flac",
        "video/mp4",
        "video/webm",
        "video/ogg",
        "video/quicktime",
        "application/pdf",
    }
)
SINGLE_BYTE_RANGE = re.compile(r"^bytes=(\d+-\d*|-\d+)$")
CACHE_CONTROL = "private, max-age=86400, immutable"
STREAM_RETRY_AFTER_SECONDS = "5"
ETAG_PRECONDITION_HEADERS = ("HTTP_IF_MATCH", "HTTP_IF_NONE_MATCH")


def _disposition(content_type: str | None) -> tuple[str, bool]:
    base_type = (content_type or "").split(";")[0].strip().lower()
    is_inline = is_inline_safe_content_type(base_type) or base_type in INLINE_MIMES
    return (base_type, False) if is_inline else ("application/octet-stream", True)


def _single_byte_range(header: str | None) -> str | None:
    return header if header and SINGLE_BYTE_RANGE.match(header) else None


def _without_content_type(response: HttpResponse) -> HttpResponse:
    # Django defaults to text/html, which makes CSPMiddleware attach the app's HTML policy instead of
    # `default-src 'none'`.
    del response["Content-Type"]
    return response


def _bodiless_response(status: int, headers: dict[str, str] | None = None) -> HttpResponse:
    return _without_content_type(HttpResponse(status=status, headers=headers))


def _requested_range(request: Request, etag: str) -> str | None:
    # A client sends If-Range to resume the copy it holds part of. Any other validator, a date
    # included because blobs have no modification time, means that copy is stale, so it gets the whole blob.
    if request.headers.get("If-Range", etag) != etag:
        return None
    return _single_byte_range(request.headers.get("Range"))


def _precondition_response(request: Request, etag: str) -> HttpResponse | None:
    # Blobs have no modification time, so only the ETag preconditions apply. Django answers a date
    # precondition it cannot evaluate, such as If-Unmodified-Since, with 412.
    etag_request = HttpRequest()
    etag_request.method = request.method
    etag_request.path = request.path
    etag_request.META = {key: request.META[key] for key in ETAG_PRECONDITION_HEADERS if key in request.META}
    validators = HttpResponse(headers={"ETag": etag, "Cache-Control": CACHE_CONTROL})
    response = get_conditional_response(etag_request, etag=etag, response=validators)
    if response is None or response is validators:
        return None
    return _without_content_type(response)


def _blob_headers(stored_content_type: str | None, content_length: int | None, etag: str) -> tuple[str, dict[str, str]]:
    content_type, is_attachment = _disposition(stored_content_type)
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": CACHE_CONTROL,
        "ETag": etag,
        "X-Content-Type-Options": "nosniff",
    }
    if content_length is not None:
        headers["Content-Length"] = str(content_length)
    if is_attachment:
        # Bare attachment: a filename here would override the frontend's `download` attribute.
        headers["Content-Disposition"] = "attachment"
    return content_type, headers


class _StreamSlots:
    def __init__(self) -> None:
        self.active = 0
        self.active_by_team: Counter[int] = Counter()
        self.lock = threading.Lock()
        # Team ids of releases from `_StreamSlot.__del__` that found the lock taken. The next
        # reservation applies them.
        self.deferred_releases: deque[int] = deque()

    def try_reserve(self, team_id: int) -> "_StreamSlot | None":
        with self.lock:
            while self.deferred_releases:
                self.free_while_locked(self.deferred_releases.popleft())
            if (
                self.active >= settings.AI_BLOB_MAX_CONCURRENT_STREAMS_PER_PROCESS
                or self.active_by_team[team_id] >= settings.AI_BLOB_MAX_CONCURRENT_STREAMS_PER_PROJECT
            ):
                return None
            self.active += 1
            self.active_by_team[team_id] += 1
        return _StreamSlot(self, team_id)

    def free_while_locked(self, team_id: int) -> None:
        self.active -= 1
        self.active_by_team[team_id] -= 1
        if self.active_by_team[team_id] <= 0:
            del self.active_by_team[team_id]


class _StreamSlot:
    def __init__(self, slots: _StreamSlots, team_id: int) -> None:
        self._slots = slots
        self._team_id = team_id
        self._released = False

    def release(self) -> None:
        with self._slots.lock:
            if self._released:
                return
            self._released = True
            self._slots.free_while_locked(self._team_id)

    def __del__(self) -> None:
        # Django's ASGI handler can drop a response without closing it, for example when the client
        # disconnects during the response middleware, so the slot would never come back. Garbage
        # collection can run on a thread that holds the lock, so this never blocks on it.
        if self._released:
            return
        self._released = True
        if self._slots.lock.acquire(blocking=False):
            try:
                self._slots.free_while_locked(self._team_id)
            finally:
                self._slots.lock.release()
        else:
            self._slots.deferred_releases.append(self._team_id)


_stream_slots = _StreamSlots()
_blob_io_executor = ThreadPoolExecutor(max_workers=settings.AI_BLOB_STREAM_THREADS, thread_name_prefix="ai-blob-io")


class AIBlobViewSet(TeamAndOrgViewSetMixin, viewsets.ViewSet):
    # llm_analytics (not INTERNAL) so resource-level access controls apply to blob reads,
    # whether the caller uses a session or a personal API key. Listing "serve" as a read
    # action lets keys with the llm_analytics:read scope reach it.
    scope_object = "llm_analytics"
    scope_object_read_actions = ["serve"]
    # A blob can belong to any AI event, so a grant on one llm_analytics object must not open them all.
    requires_resource_level_access = True

    def get_throttles(self) -> list[BaseThrottle]:
        return [*super().get_throttles(), AIBlobBurstThrottle(), AIBlobSustainedThrottle()]

    def _content_is_restricted(self, request: Request) -> bool:
        # A blob is content-addressed and shared across events and properties, so the endpoint
        # cannot tell which property a hash came from. Any restricted AI content property denies the read.
        restrictions = get_restricted_properties_with_group_type_index_for_team(
            user=cast("User", request.user), team_id=self.team_id
        )
        restricted_names = split_restricted_property_names(restrictions).event
        return any(
            property_key_overlaps_restriction(name, restricted_names) for name in get_ai_event_limits().heavy_properties
        )

    @extend_schema(
        responses={
            (200, "*/*"): OpenApiTypes.BINARY,
            (206, "*/*"): OpenApiTypes.BINARY,
            304: OpenApiResponse(description="The `If-None-Match` header matches the blob's ETag."),
            403: OpenApiResponse(description="You do not have access to AI content properties in this project."),
            404: OpenApiResponse(description="No blob with this hash is stored for this project."),
            416: OpenApiResponse(description="The requested byte range is outside the blob."),
            503: OpenApiResponse(
                description="Too many blob downloads are in progress. Retry after the seconds in the `Retry-After` header."
            ),
        },
        description=(
            "Returns the bytes of an AI blob stored for this project. "
            "Events reference a blob with a pointer in the form `phaiblob://v1/sha256/<hash>`. "
            "Replace the pointer with the path `v1/sha256/<hash>` under this endpoint to fetch it. "
            "Any query string on the pointer, such as `?mime=...&size=...`, is ignored. "
            "A blob never changes, so clients can cache it by hash. "
            "The `Range` header is supported for a single byte range."
        ),
        tags=["AI observability"],
    )
    @action(detail=False, methods=["GET"], url_path=r"v1/sha256/(?P<hash>[0-9a-f]{64})")
    def serve(self, request: Request, hash: str, **kwargs) -> HttpResponse | StreamingHttpResponse:
        if self._content_is_restricted(request):
            raise PermissionDenied("You do not have access to AI content properties.")
        etag = f'"{hash}"'
        key = blob_key(self.team_id, hash)
        precondition = _precondition_response(request, etag)
        if precondition is not None:
            # A 304 would keep a deleted blob alive in the client's cache.
            if precondition.status_code == 304 and not self._blob_exists(key):
                return _bodiless_response(404)
            return precondition
        if request.method == "HEAD":
            return self._head_response(key, etag)
        slot = _stream_slots.try_reserve(self.team_id)
        if slot is None:
            return _bodiless_response(503, {"Retry-After": STREAM_RETRY_AFTER_SECONDS})
        try:
            response = self._get_response(request, key, etag, slot)
        except BaseException:
            slot.release()
            raise
        if not response.streaming:
            slot.release()
        return response

    def _get_response(
        self, request: Request, key: str, etag: str, slot: _StreamSlot
    ) -> HttpResponse | StreamingHttpResponse:
        try:
            stream = object_storage.open_object(
                key,
                bucket=settings.AI_BLOB_S3_BUCKET,
                byte_range=_requested_range(request, etag),
            )
        except ObjectStorageRangeNotSatisfiable as e:
            headers = {"Accept-Ranges": "bytes"}
            if e.object_size is not None:
                headers["Content-Range"] = f"bytes */{e.object_size}"
            return _bodiless_response(416, headers)
        if stream is None:
            return _bodiless_response(404)

        def close() -> None:
            try:
                stream.close()
            finally:
                slot.release()

        body = ClosableAsyncStream(stream.chunks, close=close, executor=_blob_io_executor)
        try:
            return self._blob_response(stream, body, etag)
        except BaseException:
            body.close()
            raise

    def _blob_exists(self, key: str) -> bool:
        return object_storage.head_object_strict(key, bucket=settings.AI_BLOB_S3_BUCKET) is not None

    def _head_response(self, key: str, etag: str) -> HttpResponse:
        metadata = object_storage.head_object_strict(key, bucket=settings.AI_BLOB_S3_BUCKET)
        if metadata is None:
            return _bodiless_response(404)
        content_type, headers = _blob_headers(metadata.get("ContentType"), metadata.get("ContentLength"), etag)
        return HttpResponse(content_type=content_type, headers=headers)

    def _blob_response(self, stream: StoredObjectStream, body: ClosableAsyncStream, etag: str) -> StreamingHttpResponse:
        content_type, headers = _blob_headers(stream.content_type, stream.content_length, etag)
        if stream.content_range:
            headers["Content-Range"] = stream.content_range
        status = 206 if stream.content_range else 200
        return streaming_response(body, content_type=content_type, status=status, headers=headers)
