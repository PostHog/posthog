"""Customer file uploads through the public widget API.

Anyone who holds a widget token can call the upload endpoint, so an upload is not a public file
yet. It is stored pending, which the media route does not serve, and bound to its uploader. Only
a message from the same uploader makes it a ticket attachment. A widget response gives the file's
URL only to a viewer with a verified identity.
"""

import uuid
import hashlib
from datetime import timedelta
from io import BytesIO
from typing import Any

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

import structlog
from PIL import ExifTags, Image

from posthog.dataclasses import frozen
from posthog.models.team import Team
from posthog.models.uploaded_media import UploadedMedia, is_inline_safe_content_type, sniff_image_content_type
from posthog.token_bucket import BucketDecision, BucketUnavailable, Budget, consume

from products.conversations.backend.services.attachments import (
    CONVERSATIONS_ATTACHMENT_MEDIA_PURPOSE,
    build_content_with_images,
    sanitize_attachment_filename,
    save_uploaded_media,
)

logger = structlog.get_logger(__name__)

WIDGET_ATTACHMENT_MAX_BYTES = 10 * 1024 * 1024
WIDGET_MAX_ATTACHMENTS_PER_MESSAGE = 5
# How long an upload waits for its message. The abandoned-upload sweep deletes the file later.
WIDGET_ATTACHMENT_CLAIM_SECONDS = 60 * 60
# Longer than the claim window, so the sweep never deletes an upload that a message can still take.
WIDGET_ATTACHMENT_ABANDONED_AFTER = timedelta(hours=2)
ABANDONED_UPLOAD_SWEEP_BATCH_SIZE = 5000

PDF_CONTENT_TYPE = "application/pdf"
_PDF_MAGIC = b"%PDF-"

# Unverified uploaders can create a new session for each request, so a limit for each session
# would not hold. They share one budget for the team, separate from verified uploaders, so a
# flood of unverified uploads cannot stop a verified customer from attaching a file.
UNVERIFIED_TEAM_UPLOAD_BUDGET = Budget(burst=60, per_hour=30)
# Smaller than the team budget, so one address cannot use up the team budget alone.
UNVERIFIED_IP_UPLOAD_BUDGET = Budget(burst=10, per_hour=10)
VERIFIED_UPLOADER_BUDGET = Budget(burst=10, per_hour=30)
# A team signs its own identities, so the budget for each identity does not bound the team.
VERIFIED_TEAM_UPLOAD_BUDGET = Budget(burst=600, per_hour=600)

# The Comment.item_context key that lists a widget message's attachments, so a response can
# show them without their URLs.
WIDGET_ATTACHMENTS_CONTEXT_KEY = "widget_attachments"


class WidgetAttachmentUnavailable(Exception):
    """An attachment ID is unknown, expired, already used, or belongs to another uploader."""


@frozen
class WidgetUploader:
    key: str
    verified: bool


@frozen
class StagedWidgetAttachment:
    id: str
    media_id: str
    name: str
    content_type: str
    size: int


@frozen
class WidgetMessageBody:
    content: str
    rich_content: dict[str, Any] | None
    attachments: list[dict[str, str]]


def _digest(kind: str, value: str) -> str:
    return hashlib.sha256(f"{kind}:{value}".encode()).hexdigest()


def widget_uploader(*, widget_session_id: str, verified_distinct_id: str | None) -> WidgetUploader:
    """Who an upload belongs to. A verified identity takes priority, as in the other widget endpoints."""
    if verified_distinct_id is not None:
        return WidgetUploader(key=_digest("identity", verified_distinct_id), verified=True)
    return WidgetUploader(key=_digest("session", widget_session_id), verified=False)


def sniff_widget_attachment_content_type(content: bytes) -> str | None:
    """The content type to store, read from the bytes, or None for a file type the widget does not accept."""
    image_content_type = sniff_image_content_type(content)
    if image_content_type is not None:
        return image_content_type
    if content.startswith(_PDF_MAGIC):
        return PDF_CONTENT_TYPE
    return None


def strip_image_metadata(content: bytes, content_type: str) -> bytes | None:
    """The image without the metadata a camera adds, or None when it cannot be written again.

    A phone photo holds its GPS position, capture time and device in EXIF and XMP. Only JPEG is
    rewritten, because that is the format phone cameras produce among the accepted types. The
    orientation tag stays, so the photo still shows the right way up.
    """
    if content_type != "image/jpeg":
        return content
    try:
        with Image.open(BytesIO(content), formats=("JPEG",)) as image:
            kept = Image.Exif()
            orientation = image.getexif().get(ExifTags.Base.Orientation)
            if orientation is not None:
                kept[ExifTags.Base.Orientation] = orientation
            output = BytesIO()
            # "keep" reuses the source quantization tables, so the rewrite does not degrade the photo.
            image.save(
                output,
                format="JPEG",
                quality="keep",
                exif=kept.tobytes(),
                icc_profile=image.info.get("icc_profile"),
            )
    except Exception:
        logger.warning("conversations_widget_attachment_metadata_strip_failed", exc_info=True)
        return None
    return output.getvalue()


def take_widget_upload_budget(team: Team, uploader: WidgetUploader, ip_address: str) -> bool:
    if uploader.verified:
        checks = [
            (f"conversations_widget_upload:verified:{team.id}:{uploader.key}", VERIFIED_UPLOADER_BUDGET),
            (f"conversations_widget_upload:verified_team:{team.id}", VERIFIED_TEAM_UPLOAD_BUDGET),
        ]
    else:
        ip_digest = hashlib.sha256(ip_address.encode()).hexdigest()
        # The address budget goes first, so a request that it refuses takes nothing from the team budget.
        checks = [
            (f"conversations_widget_upload:unverified_ip:{team.id}:{ip_digest}", UNVERIFIED_IP_UPLOAD_BUDGET),
            (f"conversations_widget_upload:unverified:{team.id}", UNVERIFIED_TEAM_UPLOAD_BUDGET),
        ]
    for key, budget in checks:
        match consume(key, budget):
            case BucketDecision(allowed=False):
                return False
            case BucketUnavailable():
                # Without the limiter, only an uploader that the team's backend signed for can upload.
                return uploader.verified
    return True


def _staged_cache_key(team_id: int, attachment_id: str) -> str:
    return f"conversations:widget_attachment:{team_id}:{attachment_id}"


def stage_widget_attachment(
    team: Team, uploader: WidgetUploader, file_name: str | None, content_type: str, content: bytes
) -> StagedWidgetAttachment | None:
    """Store an upload as a pending file bound to its uploader. Returns None when storage fails.

    The returned ID is random and is not the media ID, because the public URL follows from the media ID.
    """
    name = sanitize_attachment_filename(file_name)
    media = save_uploaded_media(team, name, content_type, content, validate_images=False, pending=True)
    if media is None:
        return None
    staged = StagedWidgetAttachment(
        id=str(uuid.uuid4()),
        media_id=str(media.id),
        name=name,
        content_type=content_type,
        size=len(content),
    )
    cache.set(
        _staged_cache_key(team.id, staged.id),
        {
            "media_id": staged.media_id,
            "uploader": uploader.key,
            "name": staged.name,
            "content_type": staged.content_type,
            "size": staged.size,
        },
        timeout=WIDGET_ATTACHMENT_CLAIM_SECONDS,
    )
    return staged


def resolve_staged_attachments(
    team: Team, uploader: WidgetUploader, attachment_ids: list[str]
) -> list[StagedWidgetAttachment]:
    """Look up the uploads a message names. Raises WidgetAttachmentUnavailable unless all belong to the uploader."""
    staged: list[StagedWidgetAttachment] = []
    for attachment_id in attachment_ids:
        entry = cache.get(_staged_cache_key(team.id, attachment_id))
        if not isinstance(entry, dict) or entry.get("uploader") != uploader.key:
            raise WidgetAttachmentUnavailable(attachment_id)
        staged.append(
            StagedWidgetAttachment(
                id=attachment_id,
                media_id=entry["media_id"],
                name=entry["name"],
                content_type=entry["content_type"],
                size=entry["size"],
            )
        )
    return staged


def activate_staged_attachments(team: Team, staged: list[StagedWidgetAttachment]) -> list[dict[str, str]]:
    """Make the uploads servable and return them as message attachments.

    Call this in the transaction that creates the message. The conditional update is what stops
    two messages from taking the same upload: the second one matches no pending row and raises,
    which rolls its transaction back.
    """
    if not staged:
        return []
    media_ids = [item.media_id for item in staged]
    activated = UploadedMedia.objects.filter(
        team_id=team.id, id__in=media_ids, pending=True, purpose=CONVERSATIONS_ATTACHMENT_MEDIA_PURPOSE
    ).update(pending=False)
    if activated != len(media_ids):
        raise WidgetAttachmentUnavailable(", ".join(item.id for item in staged))
    claim_keys = [_staged_cache_key(team.id, item.id) for item in staged]
    # A rollback makes the uploads pending again, and their claims must still be there for a retry.
    transaction.on_commit(lambda: cache.delete_many(claim_keys))
    urls = {
        str(media.id): media.get_absolute_url()
        for media in UploadedMedia.objects.filter(team_id=team.id, id__in=media_ids)
    }
    return [{"name": item.name, "content_type": item.content_type, "url": urls[item.media_id]} for item in staged]


def build_widget_message(text: str, attachments: list[dict[str, str]]) -> tuple[str, dict[str, Any] | None]:
    """The stored content and rich_content of a widget message.

    Only rich_content carries the attachment URLs. The plain content names the files, because
    the ticket list preview copies it and every widget session can read that preview.
    """
    if not attachments:
        return text, None
    images = [attachment for attachment in attachments if is_inline_safe_content_type(attachment["content_type"])]
    files = [attachment for attachment in attachments if attachment not in images]
    _, rich_content = build_content_with_images(text, None, images, files)
    names = "\n".join(attachment["name"] for attachment in attachments)
    return "\n\n".join(part for part in (text, names) if part), rich_content


def widget_attachments_context(attachments: list[dict[str, str]]) -> dict[str, Any]:
    return {WIDGET_ATTACHMENTS_CONTEXT_KEY: attachments} if attachments else {}


def widget_message_body(
    content: str | None,
    rich_content: dict[str, Any] | None,
    item_context: dict[str, Any] | None,
    *,
    show_attachment_urls: bool,
) -> WidgetMessageBody:
    """What a widget response shows of a message. Without show_attachment_urls, files appear by name only."""
    files = (item_context or {}).get(WIDGET_ATTACHMENTS_CONTEXT_KEY)
    if not isinstance(files, list) or not files:
        return WidgetMessageBody(content=content or "", rich_content=rich_content, attachments=[])
    if show_attachment_urls:
        return WidgetMessageBody(content=content or "", rich_content=rich_content, attachments=files)

    lines = [line for raw_line in (content or "").split("\n") if (line := raw_line.strip())]
    return WidgetMessageBody(
        content=content or "",
        rich_content={
            "type": "doc",
            "content": [{"type": "paragraph", "content": [{"type": "text", "text": line}]} for line in lines],
        },
        attachments=[{"name": attachment["name"], "content_type": attachment["content_type"]} for attachment in files],
    )


def sweep_abandoned_widget_uploads() -> int:
    """Delete widget uploads that no message took. Returns the number of files removed.

    The widget upload endpoint is public, so abandoned uploads can arrive faster than the daily
    sweep of all pending media removes them.
    """
    # posthog.tasks imports every core task module, and conversations signals import this module during Django setup.
    from posthog.tasks.uploaded_media import (
        sweep_abandoned_media_upload,  # noqa: PLC0415 — keeps the heavy dep off the import path
    )

    cutoff = timezone.now() - WIDGET_ATTACHMENT_ABANDONED_AFTER
    abandoned_ids = list(
        UploadedMedia.objects.filter(
            pending=True, purpose=CONVERSATIONS_ATTACHMENT_MEDIA_PURPOSE, created_at__lt=cutoff
        )
        .order_by("created_at")
        .values_list("pk", flat=True)[:ABANDONED_UPLOAD_SWEEP_BATCH_SIZE]
    )
    swept = sum(sweep_abandoned_media_upload(media_id, cutoff) for media_id in abandoned_ids)
    if swept:
        logger.info("conversations_widget_uploads_swept", swept=swept)
    return swept
