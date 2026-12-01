"""Copies images that another email tool hosts into the team's email media library.

Only the tool's own image hosts are read, over https, and redirects are not followed.
"""

import re
import time
import hashlib
from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor, wait
from urllib.parse import urlsplit

import structlog

from posthog.models import Team, User
from posthog.models.uploaded_media import MEDIA_PURPOSE_EMAIL, ObjectStorageUnavailable, UploadedMedia, sniff_image

from products.workflows.backend.facade.contracts import EmailImageSource, ImageBudget
from products.workflows.backend.services.remote_images import fetch_image

logger = structlog.get_logger(__name__)

_AUTHORITY_END = re.compile(r"[/?#]")
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")
_MAX_BYTES = 4 * 1024 * 1024
_MAX_SECONDS_PER_IMAGE = 30
_DOWNLOAD_THREADS = 4


def is_hosted(url: str, source: EmailImageSource) -> bool:
    """Whether `url` is an https address on one of the tool's image hosts, and nothing a parser could read otherwise."""
    try:
        parts = urlsplit(url)
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        return False
    authority = _AUTHORITY_END.split(url.partition("//")[2], maxsplit=1)[0]
    if not authority.isascii() or not authority.isprintable() or "\\" in authority or _UNSTORABLE.search(url):
        return False
    return (
        parts.scheme == "https"
        and parts.username is None
        and port is None
        and (host in source.hosts or any(host.endswith(f".{suffix}") for suffix in source.host_suffixes))
    )


def copy_images(
    team: Team, user: User, urls: Iterable[str], source: EmailImageSource, budget: ImageBudget
) -> Mapping[str, str]:
    """Source URL to media library URL, for every image that is in the library now."""
    copied: dict[str, str] = {}
    names = {url: file_name(url, source) for url in urls if is_hosted(url, source)}
    existing: dict[str, UploadedMedia] = {}
    for media in (
        UploadedMedia.objects.filter(
            team_id=team.pk,
            created_by=user,
            purpose=MEDIA_PURPOSE_EMAIL,
            file_name__in=set(names.values()),
            pending=False,
            archived_at__isnull=True,
        )
        .exclude(media_location__isnull=True)
        .exclude(media_location="")
        .order_by("created_at")
    ):
        existing.setdefault(media.file_name, media)
    taken_down = set(
        UploadedMedia.objects.filter(
            team_id=team.pk,
            purpose=MEDIA_PURPOSE_EMAIL,
            file_name__in=set(names.values()),
            serving_disabled_at__isnull=False,
        ).values_list("file_name", flat=True)
    )
    to_download: list[str] = []
    for url, name in names.items():
        if name in taken_down:
            continue
        if name in existing:
            copied[url] = existing[name].get_absolute_url()
        else:
            to_download.append(url)
    to_download = to_download[: max(budget.remaining, 0)]
    budget.remaining -= len(to_download)
    pool = ThreadPoolExecutor(max_workers=_DOWNLOAD_THREADS)
    try:
        for start in range(0, len(to_download), _DOWNLOAD_THREADS):
            if time.monotonic() >= budget.deadline:
                break
            futures = {
                pool.submit(_download, url, budget.deadline): url
                for url in to_download[start : start + _DOWNLOAD_THREADS]
            }
            done, _ = wait(futures, timeout=max(budget.deadline - time.monotonic(), 0))
            for future, url in futures.items():
                content = future.result() if future in done else None
                if content is None or time.monotonic() > budget.deadline:
                    continue
                media = _save(team, user, names[url], content)
                if media is not None:
                    copied[url] = media.get_absolute_url()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return copied


def _download(url: str, deadline: float) -> bytes | None:
    deadline = min(deadline, time.monotonic() + _MAX_SECONDS_PER_IMAGE)
    fetched = fetch_image(url, deadline=deadline, max_bytes=_MAX_BYTES)
    failure = "too_slow" if fetched.content is not None and time.monotonic() > deadline else fetched.failure
    if failure is not None:
        logger.info("workflows.import.image_download_failed", status=fetched.status, reason=failure)
        return None
    return fetched.content


def _save(team: Team, user: User, name: str, content: bytes) -> UploadedMedia | None:
    sniffed = sniff_image(content)
    if sniffed is None:
        return None
    try:
        media = UploadedMedia.save_content(
            team=team,
            created_by=user,
            file_name=name,
            content_type=sniffed.content_type,
            content=content,
            purpose=MEDIA_PURPOSE_EMAIL,
        )
    except ObjectStorageUnavailable:
        UploadedMedia.objects.filter(
            team=team, purpose=MEDIA_PURPOSE_EMAIL, file_name=name, media_location__isnull=True
        ).delete()
        return None
    if media is None:
        return None
    media.size_bytes = len(content)
    media.width = sniffed.width
    media.height = sniffed.height
    media.save(update_fields=["size_bytes", "width", "height"])
    return media


def file_name(url: str, source: EmailImageSource) -> str:
    digest = hashlib.sha256(url.encode()).hexdigest()[:12]
    base = urlsplit(url).path.rsplit("/", 1)[-1] or "image"
    return f"{source.key}-{digest}-{base}"[:200]
